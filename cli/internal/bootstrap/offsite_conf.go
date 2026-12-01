package bootstrap

import (
	"encoding/json"
	"fmt"
	"strings"

	"github.com/jdwlabs/platform/internal/rclone"
)

// validateOffsiteDriveConf checks the Drive half of kv/rclone-offsite. The
// off-site job runs unattended at 03:15, so a block it cannot use is found out
// the next morning, not when it is seeded.
func validateOffsiteDriveConf(s string) error {
	tok := rclone.Value(s, "offsite-drive", "token")
	if tok == "" {
		return fmt.Errorf("[offsite-drive] has no token = {...} line")
	}
	var parsed map[string]any
	if err := json.Unmarshal([]byte(tok), &parsed); err != nil {
		return fmt.Errorf("[offsite-drive] token is not valid JSON: %w", err)
	}
	for _, k := range []string{"access_token", "refresh_token"} {
		if _, ok := parsed[k]; !ok {
			return fmt.Errorf("[offsite-drive] token JSON missing %s", k)
		}
	}
	// The shared client is being retired and its refresh tokens expire after
	// seven days, so a block without the owner's own client would stop the
	// copy a week after it started.
	if rclone.InspectRemote(s, "offsite-drive") != rclone.OwnClient {
		return fmt.Errorf("[offsite-drive] needs both client_id and client_secret of your own OAuth client")
	}
	// drive.file is what keeps the cluster's token away from the rest of the
	// Drive; the config line is not the limit (the token's own scope is, set
	// when it was authorized), but a block that does not even claim it was
	// made the wrong way.
	if rclone.Value(s, "offsite-drive", "scope") != "drive.file" {
		return fmt.Errorf("[offsite-drive] needs scope = drive.file")
	}
	return validateCrypt(s, "offsite-drive-crypt", "offsite-drive:jdwlabs-offsite")
}

// validateOffsiteB2Conf checks the B2 half. directory_name_encryption must be
// off because the bucket's lifecycle rules match on the plaintext weekly/ and
// monthly/ prefixes; with it on they would match nothing and nothing would
// ever expire.
func validateOffsiteB2Conf(s string) error {
	if rclone.Value(s, "offsite-b2", "account") == "" || rclone.Value(s, "offsite-b2", "key") == "" {
		return fmt.Errorf("[offsite-b2] needs account (application key ID) and key")
	}
	if rclone.Value(s, "offsite-b2-bucket", "type") != "alias" ||
		!strings.HasPrefix(rclone.Value(s, "offsite-b2-bucket", "remote"), "offsite-b2:") {
		return fmt.Errorf("[offsite-b2-bucket] must be an alias onto offsite-b2:<bucket>")
	}
	if err := validateCrypt(s, "offsite-b2-crypt", "offsite-b2-bucket:"); err != nil {
		return err
	}
	if rclone.Value(s, "offsite-b2-crypt", "directory_name_encryption") != "false" {
		return fmt.Errorf("[offsite-b2-crypt] needs directory_name_encryption = false so the bucket's lifecycle prefixes match")
	}
	return nil
}

func validateCrypt(s, name, remotePrefix string) error {
	if rclone.Value(s, name, "type") != "crypt" {
		return fmt.Errorf("[%s] is missing or not type = crypt", name)
	}
	// Exact, not a prefix: the size guard measures a fixed folder, and a crypt
	// pointed anywhere else would be measured as empty and never refuse.
	if rclone.Value(s, name, "remote") != remotePrefix {
		return fmt.Errorf("[%s] remote must be exactly %s", name, remotePrefix)
	}
	// password2 is the salt; without it the key is weaker and a later addition
	// would make every existing object unreadable.
	if rclone.Value(s, name, "password") == "" || rclone.Value(s, name, "password2") == "" {
		return fmt.Errorf("[%s] needs both password and password2", name)
	}
	return nil
}
