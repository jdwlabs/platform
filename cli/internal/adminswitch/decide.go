package adminswitch

import (
	"context"
	"strings"
	"time"
)

// settleMargin is how far past the longest window a run can have last changed
// and still be worth spending API calls on.
const settleMargin = 10 * time.Minute

// clockTolerance is how far ahead of our clock an approval may be.
const clockTolerance = 2 * time.Minute

// maxApprovalWait is how long after its request an approval still opens a page.
// A wait timer or a slow job on the environment could otherwise hold an approved
// run back and open the page days later, when nobody expects it.
const maxApprovalWait = 30 * time.Minute

// closeRecheck is how long a close-all that looks unapproved is asked about
// again, in case GitHub's answer was stale. It is bounded because every check
// spends the shared hourly allowance.
const closeRecheck = 6 * time.Minute

// Grant is one approved opening.
type Grant struct {
	Page       string
	RunID      int64
	ApprovedAt time.Time
	ExpiresAt  time.Time
}

// Decision is the wanted state after one successful read of the run list.
type Decision struct {
	Open map[string]Grant
	// Unknown holds runs that could not be checked this time. A route already
	// open for one stays until its own expiry; none is created for it.
	Unknown map[int64]bool
	// Early holds approved runs refused for now because their approval is in
	// the future by our clock.
	Early []int64
}

type verdict struct {
	approved     bool
	at           time.Time
	attempt      int
	recheckUntil time.Time
}

// Rules decides which runs count.
type Rules struct {
	Owner string
	// OwnerID is the account's number. A login can be taken by somebody else
	// after a rename; the number cannot.
	OwnerID     int64
	Environment string
	Path        string

	cache         map[int64]verdict
	closedThrough time.Time
}

func (r *Rules) candidate(run Run) (Request, bool) {
	if run.Event != "workflow_dispatch" || run.Status != "completed" || run.Conclusion != "success" ||
		run.HeadBranch != "main" || run.Path != r.Path {
		return Request{}, false
	}
	req, ok := ParseRequest(run.DisplayTitle)
	// A re-run shares its run's review history, so an earlier approval cannot
	// be told apart from a fresh one. Closing is safe on any attempt.
	if !ok || (!req.CloseAll && run.RunAttempt != 1) {
		return Request{}, false
	}
	return req, true
}

// verify reports whether the owner approved the run, and when. The review
// history carries no time of its own, so the gated job's completion stands in:
// it cannot start before the approval and takes seconds.
func (r *Rules) verify(ctx context.Context, gh *GitHub, run Run, closing bool, now time.Time) (verdict, error) {
	id := run.ID
	old, cached := r.cache[id]
	cached = cached && old.attempt == run.RunAttempt
	if cached && (old.approved || !closing || !now.Before(old.recheckUntil)) {
		return old, nil
	}
	reviews, err := gh.reviews(ctx, id)
	if err != nil {
		return verdict{}, err
	}
	v := verdict{}
	if r.approvedByOwner(reviews, closing) {
		jobs, err := gh.jobs(ctx, id)
		if err != nil {
			return verdict{}, err
		}
		if len(jobs) == 1 && jobs[0].Status == "completed" && jobs[0].Conclusion == "success" && !jobs[0].CompletedAt.IsZero() {
			v = verdict{approved: true, at: jobs[0].CompletedAt}
		}
	}
	v.attempt = run.RunAttempt
	if cached {
		v.recheckUntil = old.recheckUntil
	} else {
		v.recheckUntil = now.Add(closeRecheck)
	}
	if r.cache == nil {
		r.cache = map[int64]verdict{}
	}
	r.cache[id] = v
	return v, nil
}

// approvedByOwner ignores an earlier rejection when closing: a re-run shares the
// history, and it must not stop a later approval from closing pages.
func (r *Rules) approvedByOwner(reviews []review, closing bool) bool {
	approved := false
	for _, rv := range reviews {
		ours := false
		for _, env := range rv.Environments {
			ours = ours || env.Name == r.Environment
		}
		if !ours {
			continue
		}
		if rv.State == "rejected" && !closing {
			return false
		}
		approved = approved || (rv.State == "approved" && r.isOwner(rv))
	}
	return approved
}

func (r *Rules) isOwner(rv review) bool {
	return r.OwnerID != 0 && rv.User.ID == r.OwnerID && strings.EqualFold(rv.User.Login, r.Owner)
}

// Decide works out the wanted state from the run list.
func (r *Rules) Decide(ctx context.Context, gh *GitHub, runs []Run, now time.Time) (Decision, []error) {
	type opening struct {
		grant   Grant
		created time.Time
	}
	d := Decision{Open: map[string]Grant{}, Unknown: map[int64]bool{}}
	var errs []error
	unchecked := map[int64]time.Time{}
	var opens []opening
	var closes []Run
	earliest := now
	for _, run := range runs {
		req, ok := r.candidate(run)
		if !ok {
			continue
		}
		if req.CloseAll {
			closes = append(closes, run)
			continue
		}
		if run.UpdatedAt.Before(now.Add(-MaxWindow - settleMargin)) {
			continue
		}
		v, err := r.verify(ctx, gh, run, false, now)
		if err != nil {
			unchecked[run.ID] = run.CreatedAt
			errs = append(errs, err)
		}
		if run.CreatedAt.Before(earliest) {
			earliest = run.CreatedAt
		}
		if err != nil || !v.approved {
			continue
		}
		// Both times are GitHub's, so our own clock plays no part.
		if v.at.Sub(run.CreatedAt) > maxApprovalWait {
			continue
		}
		// With a slow clock the limit below would move forward at every poll.
		// Judged here each time, so the refusal lifts when the clock catches up.
		if v.at.After(now.Add(clockTolerance)) {
			d.Early = append(d.Early, run.ID)
			continue
		}
		expires := v.at.Add(req.Duration)
		if limit := now.Add(req.Duration); expires.After(limit) {
			expires = limit
		}
		opens = append(opens, opening{
			grant:   Grant{Page: req.Page, RunID: run.ID, ApprovedAt: v.at, ExpiresAt: expires},
			created: run.CreatedAt,
		})
	}

	// Closes are only worth checking against something they could close.
	closedThrough := r.closedThrough
	if len(opens) > 0 || len(unchecked) > 0 {
		for _, run := range closes {
			if run.UpdatedAt.Before(earliest) {
				continue
			}
			v, err := r.verify(ctx, gh, run, true, now)
			switch {
			case err != nil:
				// Closing on an unchecked request is the safe mistake, but it
				// is not remembered, so it lifts once the check succeeds.
				errs = append(errs, err)
				if run.UpdatedAt.After(closedThrough) {
					closedThrough = run.UpdatedAt
				}
			case v.approved:
				if v.at.After(r.closedThrough) {
					r.closedThrough = v.at
				}
				if v.at.After(closedThrough) {
					closedThrough = v.at
				}
			}
		}
	}

	for id, created := range unchecked {
		if created.After(closedThrough) {
			d.Unknown[id] = true
		}
	}
	for _, o := range opens {
		// Compared with creation, not approval: a request already waiting when
		// everything was closed stays closed even if approved afterwards.
		if !o.created.After(closedThrough) || !o.grant.ExpiresAt.After(now) {
			continue
		}
		if best, ok := d.Open[o.grant.Page]; !ok || o.grant.ExpiresAt.After(best.ExpiresAt) {
			d.Open[o.grant.Page] = o.grant
		}
	}
	return d, errs
}
