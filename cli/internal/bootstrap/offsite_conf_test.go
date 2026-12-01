package bootstrap

import (
	"strings"
	"testing"
)

const validOffsiteDrive = `[offsite-drive]
type = drive
scope = drive.file
client_id = 1.apps.googleusercontent.com
client_secret = s
token = {"access_token":"a","refresh_token":"r"}

[offsite-drive-crypt]
type = crypt
remote = offsite-drive:jdwlabs-offsite
password = p1
password2 = p2
`

const validOffsiteB2 = `[offsite-b2]
type = b2
account = 0001
key = k

[offsite-b2-bucket]
type = alias
remote = offsite-b2:jdwlabs-offsite

[offsite-b2-crypt]
type = crypt
remote = offsite-b2-bucket:
password = p1
password2 = p2
directory_name_encryption = false
`

func TestValidateOffsiteDriveConf(t *testing.T) {
	if err := validateOffsiteDriveConf(validOffsiteDrive); err != nil {
		t.Fatalf("valid block rejected: %v", err)
	}
	for name, mutate := range map[string]func(string) string{
		"no client":     func(s string) string { return strings.ReplaceAll(s, "client_id = 1.apps.googleusercontent.com\n", "") },
		"no refresh":    func(s string) string { return strings.ReplaceAll(s, `,"refresh_token":"r"`, "") },
		"no salt":       func(s string) string { return strings.ReplaceAll(s, "password2 = p2\n", "") },
		"plain remote":  func(s string) string { return strings.ReplaceAll(s, "type = crypt", "type = alias") },
		"other folder":  func(s string) string { return strings.ReplaceAll(s, "jdwlabs-offsite", "elsewhere") },
		"full scope":    func(s string) string { return strings.ReplaceAll(s, "scope = drive.file", "scope = drive") },
		"wrong wrapped": func(s string) string { return strings.ReplaceAll(s, "remote = offsite-drive:", "remote = gdrive:") },
	} {
		if err := validateOffsiteDriveConf(mutate(validOffsiteDrive)); err == nil {
			t.Errorf("%s: expected an error", name)
		}
	}
}

func TestValidateOffsiteB2Conf(t *testing.T) {
	if err := validateOffsiteB2Conf(validOffsiteB2); err != nil {
		t.Fatalf("valid block rejected: %v", err)
	}
	for name, mutate := range map[string]func(string) string{
		"no key": func(s string) string { return strings.ReplaceAll(s, "key = k\n", "") },
		"dir names on": func(s string) string {
			return strings.ReplaceAll(s, "directory_name_encryption = false", "directory_name_encryption = true")
		},
		"dir names unset": func(s string) string { return strings.ReplaceAll(s, "directory_name_encryption = false\n", "") },
		"no alias":        func(s string) string { return strings.ReplaceAll(s, "type = alias", "type = local") },
		"no salt":         func(s string) string { return strings.ReplaceAll(s, "password2 = p2\n", "") },
	} {
		if err := validateOffsiteB2Conf(mutate(validOffsiteB2)); err == nil {
			t.Errorf("%s: expected an error", name)
		}
	}
}

func TestValidateSeedValue_Offsite(t *testing.T) {
	if err := validateSeedValue("rclone-offsite", "drive_conf", validOffsiteDrive); err != nil {
		t.Fatal(err)
	}
	if err := validateSeedValue("rclone-offsite", "b2_conf", "[offsite-b2]\n"); err == nil {
		t.Fatal("expected an error for an incomplete b2_conf")
	}
}
