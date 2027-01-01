# Mail forwarding for jdwlabs.com

Porkbun forwards four role addresses to the owner's inbox. The forwards and
DNS records were made by hand in Porkbun: nothing in this repo creates,
restores or monitors them.

| Address                  | Purpose                                                |
|--------------------------|--------------------------------------------------------|
| `admin@jdwlabs.com`      | Administrative contact                                 |
| `security@jdwlabs.com`   | Security reports                                       |
| `postmaster@jdwlabs.com` | Mail-system contact; also receives DMARC reports       |
| `abuse@jdwlabs.com`      | Abuse reports                                          |

This is receive-only forwarding. There is no mailbox on the domain and no
sending provider.

## DNS records

As observed with `dig` on 2027-01-01:

| Name                 | Type | Value                                                        |
|----------------------|------|--------------------------------------------------------------|
| `jdwlabs.com`        | MX   | `10 fwd1.porkbun.com`, `20 fwd2.porkbun.com`                 |
| `jdwlabs.com`        | TXT  | `v=spf1 include:_spf.porkbun.com ~all`                       |
| `_dmarc.jdwlabs.com` | TXT  | `v=DMARC1; p=none; rua=mailto:postmaster@jdwlabs.com`        |

- **MX** delivers mail for the domain to Porkbun's forwarding servers.
- **SPF** lists who may send as the domain: Porkbun's servers, with anything
  else marked as a soft fail (`~all`). A domain may have only one SPF record,
  so a future sending provider's `include:` goes into this one, keeping the
  total within the limit of 10 DNS lookups. Porkbun's include used 6 of them on
  2027-01-01 (`dig +short TXT _spf.porkbun.com`).
- **DMARC** asks receivers to send aggregate reports to `postmaster@`.
  `p=none` means monitor only: mail that fails is not quarantined or rejected.

The apex also carries a Google site verification TXT record. It is unrelated;
leave it in place.

## Check the records

```bash
dig +short MX jdwlabs.com
dig +short TXT jdwlabs.com
dig +short TXT _dmarc.jdwlabs.com
```

To rule out a cached answer, ask each authoritative server:

```bash
for ns in $(dig +short NS jdwlabs.com); do
  echo "== $ns"
  dig +short @"$ns" MX jdwlabs.com
  dig +short @"$ns" TXT jdwlabs.com
  dig +short @"$ns" TXT _dmarc.jdwlabs.com
done
```

The zone has a wildcard CNAME to the apex. If `_dmarc` loses its own record,
the wildcard answers instead, so a reply that names `jdwlabs.com.` or shows the
SPF string means DMARC is missing.

## Test delivery

1. From a mailbox other than the forwarding destination, send one message to
   each of the four addresses, with a different subject for each.
2. Check that all four reach the destination inbox, and check spam.
3. If one is missing, confirm that forward exists in Porkbun and recheck the MX
   records above.

Tested on 2026-12-27: one message to each address, sent by a third-party email
service, reached the inbox (not spam).

Not tested:

- Sending from Gmail or Outlook to each address. An earlier manual test from
  another mailbox had not arrived when last checked; the cause and the sending
  provider are unknown.
- Sending from Gmail or Outlook *as* one of these addresses (an alias). No
  outgoing mail is set up for them.
- Arrival of DMARC aggregate reports.

## Change or undo

These are production DNS changes; get the owner's approval first. Make them in
Porkbun (the domain's Email Forwarding and DNS records), then run the checks
above.

| Step                | Undo                                   | Effect                                          |
|---------------------|----------------------------------------|-------------------------------------------------|
| A forward was added | Delete that forward                    | Mail to that address is no longer delivered     |
| SPF TXT was added   | Delete the `v=spf1` TXT at the apex    | The domain publishes no sender policy           |
| DMARC TXT was added | Delete the TXT at `_dmarc.jdwlabs.com` | No more reports; the wildcard answers the name  |

To undo the whole setup, delete all four forwards and both TXT records. Before
the setup the zone had no forwards, SPF or DMARC record, but already had the two
Porkbun MX records, so leave those. Delete `_dmarc` or repoint its `rua` if
`postmaster@` stops forwarding.

Porkbun added the SPF record itself with the first forward, and enabling
forwarding can remove apex MX records that are not Porkbun's. Check MX and TXT
after any change to forwarding. Removing the setup has not been rehearsed.
