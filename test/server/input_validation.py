#!/usr/bin/env python3
"""Reject invalid server inputs before any disk-holder cleanup or formatting."""
import copy
import importlib.util
import json
import os
import shlex
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]

def load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

config = load("server_config", "builder/server/config.py")

class InputValidationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.accounts = self.directory / "target-users"
        self.accounts.write_text("root\nnobody\nbin\ndaemon\nsystemd-network\ntarget-service\n")
        self.groups = self.directory / "target-groups"
        self.groups.write_text("root\nwheel\nusers\n")
        self.answers = dict(disk="/dev/test-only-A", hostname="server", username="admin",
                            password_hash="$6$testsalt$" + "A" * 86, timezone="UTC",
                            keyboard="us", locale="en_US.UTF-8")
        self.cleanup_calls = []
        self.cleanup_disk_seqs = []
        self.shared = types.SimpleNamespace(
            _install_disk=lambda ctx: ctx.user_configuration["disk_config"]["device_modifications"][0]["device"],
            release_install_disk=lambda ctx, disk_seq=None: (self.cleanup_calls.append(ctx), self.cleanup_disk_seqs.append(disk_seq)))
        package = types.ModuleType("orchestrator")
        package.__path__ = []
        self.modules = patch.dict(sys.modules, {"server_config": config, "orchestrator": package,
                                 "orchestrator.phases_impl": self.shared})
        self.modules.start()
        self.addCleanup(self.modules.stop)
        self.server = load("orchestrator.server_test", "configs/airootfs/usr/share/omarchy-iso/orchestrator/server.py")
        self.inventory = []
        self.lsblk_calls = []
        self.disk_seq = 1
        self.disk_children = []
        original = subprocess.check_output
        def check(args, *a, **kw):
            if args[0] == "localectl":
                return "us\n"
            if args[0] == "lsblk":
                self.lsblk_calls.append(list(args))
                target = args[-1] if not args[-1].startswith("-") else None
                if target:
                    self.inventory.append(target)
                    canonical = "/dev/sda" if target.startswith("/dev/disk/by-path/") else target
                else:
                    canonical = "/dev/sda"
                block = dict(path=canonical, type="disk", ro=False, size=16 * 1024**3, mountpoints=[None], model="TEST", children=list(self.disk_children))
                if self.disk_seq is not None:
                    block["disk-seq"] = self.disk_seq
                return json.dumps({"blockdevices": [block]})
            if args[0] == "findmnt":
                return ""
            return original(args, *a, **kw)
        self.patchers = [patch.object(config, "SYSTEM_USERS", self.accounts),
                         patch.object(config, "SYSTEM_GROUPS", self.groups),
                         patch.object(config, "ethernet_interfaces", return_value=[
                             {"name": "enp1s0", "mac": "52:54:00:12:34:56"},
                             {"name": "enp2s0", "mac": "52:54:00:12:34:57"}]),
                         patch.object(subprocess, "check_output", side_effect=check)]
        for item in self.patchers:
            item.start()
            self.addCleanup(item.stop)
        conf, creds = config.make_config(self.answers, 16 * 1024**3)
        self.ctx = types.SimpleNamespace(user_configuration=conf, omarchy_install=conf["omarchy_install"],
            user_credentials=creds, username="admin", defer_provisioning=False, is_protected=False,
            encrypt=False, target=Path("/mnt"), authorized_keys_path=None,
            tailscale_authkey_path=None, state={},
            state_dir=self.directory / "state", arch_config_path=self.directory / "original-config",
            creds_path=self.directory / "original-creds")

    def test_selected_disk_identity_survives_config_generation(self):
        answers = dict(self.answers, disk_seq=self.disk_seq)
        conf, creds = config.make_config(answers, 16 * 1024**3)
        self.ctx.user_configuration = conf
        self.ctx.omarchy_install = conf["omarchy_install"]
        self.ctx.user_credentials = creds
        self.assertEqual(self.ctx.omarchy_install["server"]["disk_seq"], 1)
        self.disk_seq = 2
        with self.assertRaisesRegex(ValueError, "changed since selection"):
            self.server.validate(self.ctx)
        self.assertFalse(self.ctx.state_dir.exists())
        self.assertEqual(self.cleanup_calls, [])

    def test_credentials_cannot_override_configuration(self):
        for name in ("disk_config", "disk_encryption", "kernels", "auth_config", "root_enc_password", "!users", "custom_commands"):
            with self.subTest(name=name):
                self.ctx.user_credentials[name] = {"device": "/dev/never-validated-B"}
                with self.assertRaisesRegex(ValueError, "credentials fields"):
                    self.server.validate(self.ctx)
                self.ctx.user_credentials.pop(name)
        self.assertEqual(self.inventory, [])
        self.assertFalse(self.ctx.state_dir.exists())

    def test_unknown_interface_refused_before_disk_inventory(self):
        self.answers["network_interfaces"] = {"missing0": {"ipv4": "disabled"}}
        conf, creds = config.make_config(self.answers, 16 * 1024**3)
        self.ctx.user_configuration = conf
        self.ctx.omarchy_install = conf["omarchy_install"]
        self.ctx.user_credentials = creds
        with self.assertRaisesRegex(ValueError, "undetected Ethernet"):
            self.server.validate(self.ctx)
        self.assertEqual(self.inventory, [])
        self.assertFalse(self.ctx.state_dir.exists())

    def test_detected_profiles_are_frozen_after_validation(self):
        self.server.validate(self.ctx)
        profiles = self.ctx.state["server_network_profiles"]
        self.assertEqual(sorted(profiles), ["10-enp1s0.network", "10-enp2s0.network"])
        for text in profiles.values():
            self.assertIn("DHCP=ipv4", text)
            self.assertIn("IPv6AcceptRA=yes", text)

    def test_sudo_requires_exact_true(self):
        for value in ("true", "false", 1, 0, [], None, False):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "boolean true"):
                self.ctx.user_credentials["users"][0]["sudo"] = value
                self.server.validate(self.ctx)
        self.assertEqual(self.inventory, [])

    def test_reject_legacy_plaintext_password_and_unknown_user_fields(self):
        for name in ("!password", "uid", "password", "shell"):
            self.ctx.user_credentials["users"][0][name] = "unexpected"
            with self.assertRaisesRegex(ValueError, "administrator credentials"):
                self.server.validate(self.ctx)
            self.ctx.user_credentials["users"][0].pop(name)

    def test_reject_additional_archinstall_override_fields(self):
        for name in ("disk_encryption", "!users", "root_enc_password", "profile_config", "custom_commands"):
            self.ctx.user_configuration[name] = {"unexpected": True}
            with self.assertRaisesRegex(ValueError, "configuration fields"):
                self.server.validate(self.ctx)
            self.ctx.user_configuration.pop(name)
        self.assertFalse(self.ctx.state_dir.exists())

    def test_target_accounts_are_rejected_before_disk_inventory(self):
        for name in ("bin", "daemon", "systemd-network", "target-service", "wheel"):
            self.ctx.username = name
            self.ctx.user_credentials["users"][0]["username"] = name
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "regular administrator"):
                self.server.validate(self.ctx)
        self.assertEqual(self.inventory, [])

    def test_missing_target_account_metadata_fails_closed(self):
        self.accounts.unlink()
        with self.assertRaises(FileNotFoundError):
            self.server.validate(self.ctx)
        self.assertEqual(self.inventory, [])

    def test_fixed_server_policy_rejects_overrides(self):
        for field, value in (
            ("bootloader_config", {"bootloader": "Grub"}),
            ("swap", True),
            ("mirror_config", {"custom_repositories": [{"sign_check": "Never"}]}),
            ("locale_config", {"kb_layout": "us", "sys_lang": "en_US.UTF-8", "sys_enc": "other"}),
        ):
            with self.subTest(field=field):
                original = self.ctx.user_configuration[field]
                self.ctx.user_configuration[field] = value
                with self.assertRaisesRegex(ValueError, field):
                    self.server.validate(self.ctx)
                self.ctx.user_configuration[field] = original
        self.ctx.omarchy_install["boot"]["esp_mount"] = "/foreign"
        with self.assertRaisesRegex(ValueError, "setting: boot"):
            self.server.validate(self.ctx)
        self.assertFalse(self.ctx.state_dir.exists())

    def test_groups_are_checked_and_preserved(self):
        self.ctx.user_credentials["users"][0]["groups"] = ["absent"]
        with self.assertRaisesRegex(ValueError, "groups must exist"):
            self.server.validate(self.ctx)
        self.assertEqual(self.inventory, [])
        self.ctx.user_credentials["users"][0]["groups"] = ["users"]
        self.server.validate(self.ctx)
        self.assertEqual(json.loads(self.ctx.creds_path.read_text())["users"][0]["groups"], ["users"])

    def test_unsupported_key_options_block_installation(self):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(self.directory / "key")], check=True)
        key = (self.directory / "key.pub").read_text()
        keys = self.directory / "authorized_keys"
        self.ctx.authorized_keys_path = keys
        for option in ('typo-option', 'restrict="yes"', 'from="192.0.2.0/99"', 'restrict,', 'from="unclosed'):
            with self.subTest(option=option):
                keys.write_text(option + " " + key)
                with self.assertRaisesRegex(ValueError, "entry 1"):
                    self.server.validate(self.ctx)
                self.assertFalse(self.ctx.state_dir.exists())

    def test_validated_documents_are_frozen_and_private(self):
        old_umask = os.umask(0o022)
        try:
            self.server.validate(self.ctx)
        finally:
            os.umask(old_umask)
        self.assertEqual(self.inventory, ["/dev/test-only-A"])
        for name in ("creds_path", "arch_config_path"):
            self.assertEqual(getattr(self.ctx, name).stat().st_mode & 0o777, 0o600)
        frozen = json.loads(self.ctx.arch_config_path.read_text())
        self.assertNotIn("omarchy_install", frozen)
        self.assertEqual(frozen["disk_config"], self.ctx.user_configuration["disk_config"])
        self.ctx.user_configuration["disk_config"]["device_modifications"][0]["device"] = "/dev/changed-B"
        self.ctx.user_credentials["disk_config"] = {}
        self.assertEqual(json.loads(self.ctx.arch_config_path.read_text()), frozen)
        self.assertNotIn("disk_config", json.loads(self.ctx.creds_path.read_text()))

    def test_real_keys_and_options_are_accepted_and_cached(self):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(self.directory / "key")], check=True)
        key = (self.directory / "key.pub").read_text().strip()
        keys = self.directory / "authorized_keys"
        keys.write_text('# comment\n' + key + '\nfrom="192.0.2.*",no-agent-forwarding ' + key + '\n')
        self.ctx.authorized_keys_path = keys
        self.server.validate(self.ctx)
        self.assertEqual(len(self.ctx.state["server_authorized_keys"]), 2)
        keys.write_text("changed after preflight")
        self.assertEqual(self.ctx.state["server_authorized_keys"][0], key)

    def test_invalid_key_blocks_staging(self):
        keys = self.directory / "authorized_keys"
        self.ctx.authorized_keys_path = keys
        for body in ("garbage\n", "# only a comment\n", "-----BEGIN OPENSSH PRIVATE KEY-----\n"):
            keys.write_text(body)
            with self.subTest(body=body), self.assertRaises(ValueError):
                self.server.validate(self.ctx)
            self.assertFalse(self.ctx.state_dir.exists())

    def test_one_valid_key_cannot_mask_a_malformed_entry(self):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(self.directory / "key")], check=True)
        keys = self.directory / "authorized_keys"
        keys.write_text((self.directory / "key.pub").read_text() + "invalid second entry\n")
        with self.assertRaisesRegex(ValueError, "entry 2"):
            config.authorized_keys(keys)

    def test_alias_normalization_for_archinstall_and_cleanup(self):
        alias = "/dev/disk/by-path/pci-0000:00:1f.2-ata-1"
        self.answers["disk"] = alias
        conf, creds = config.make_config(self.answers, 16 * 1024**3)
        self.ctx.user_configuration = conf
        self.ctx.omarchy_install = conf["omarchy_install"]
        self.ctx.user_credentials = creds
        self.server.validate(self.ctx)
        self.assertEqual(self.ctx.state["canonical_install_disk"], "/dev/sda")
        self.assertEqual(self.ctx.user_configuration["disk_config"]["device_modifications"][0]["device"], "/dev/sda")
        frozen = json.loads(self.ctx.arch_config_path.read_text())
        self.assertEqual(frozen["disk_config"]["device_modifications"][0]["device"], "/dev/sda")

    def test_lsblk_inventory_requests_tree_and_expected_columns(self):
        config.lsblk_inventory()
        last_call = self.lsblk_calls[-1]
        self.assertIn("--tree", last_call)
        self.assertEqual(last_call[0:3], ["lsblk", "-Jbo", "PATH,TYPE,SIZE,MOUNTPOINTS,RO,MODEL,DISK-SEQ"])

    def test_require_candidate_disk_distinguishes_partitioned_and_mounted_children(self):
        unmounted_partitioned = [
            {
                "path": "/dev/sda",
                "type": "disk",
                "ro": False,
                "size": 20 * 1024**3,
                "mountpoints": [None],
                "model": "DISK_A",
                "children": [
                    {"path": "/dev/sda1", "type": "part", "ro": False, "size": 512 * 1024**2, "mountpoints": [None]},
                    {"path": "/dev/sda2", "type": "part", "ro": False, "size": 19 * 1024**3, "mountpoints": []},
                ],
            }
        ]
        blank_disk = [
            {
                "path": "/dev/sdb",
                "type": "disk",
                "ro": False,
                "size": 16 * 1024**3,
                "mountpoints": [],
                "model": "DISK_B",
                "children": [],
            }
        ]
        mounted_child = [
            {
                "path": "/dev/sdc",
                "type": "disk",
                "ro": False,
                "size": 32 * 1024**3,
                "mountpoints": [None],
                "model": "DISK_C",
                "children": [
                    {"path": "/dev/sdc1", "type": "part", "ro": False, "size": 32 * 1024**3, "mountpoints": ["/run/archiso/bootmnt"]},
                ],
            }
        ]
        with patch.object(config, "lsblk_inventory", return_value=unmounted_partitioned):
            selected = config.require_candidate_disk("/dev/sda")
            self.assertEqual(selected["path"], "/dev/sda")
        with patch.object(config, "lsblk_inventory", return_value=blank_disk):
            selected = config.require_candidate_disk("/dev/sdb")
            self.assertEqual(selected["path"], "/dev/sdb")
        with patch.object(config, "lsblk_inventory", return_value=mounted_child):
            with self.assertRaisesRegex(ValueError, "Installation needs an unmounted writable whole disk"):
                config.require_candidate_disk("/dev/sdc")

    def test_release_disk_rejects_invalid_parsed_plans_without_cleanup(self):
        self.server.validate(self.ctx)
        canonical = self.ctx.state["canonical_install_disk"]
        def make_entry(path, wipe=True):
            return types.SimpleNamespace(wipe=wipe, device=types.SimpleNamespace(device_info=types.SimpleNamespace(path=Path(path) if path is not None else None)))
        bad_plans = [
            None,
            types.SimpleNamespace(config=None),
            types.SimpleNamespace(config=types.SimpleNamespace(disk_config=types.SimpleNamespace(device_modifications=[]))),
            types.SimpleNamespace(config=types.SimpleNamespace(disk_config=types.SimpleNamespace(device_modifications=[
                make_entry(canonical),
                make_entry("/dev/sdb"),
            ]))),
            types.SimpleNamespace(config=types.SimpleNamespace(disk_config=types.SimpleNamespace(device_modifications=[
                make_entry("/dev/sdb", wipe=True),
            ]))),
            types.SimpleNamespace(config=types.SimpleNamespace(disk_config=types.SimpleNamespace(device_modifications=[
                make_entry(canonical, wipe=False),
            ]))),
            types.SimpleNamespace(config=types.SimpleNamespace(disk_config=types.SimpleNamespace(device_modifications=[
                make_entry(canonical, wipe="true"),
            ]))),
        ]
        for plan in bad_plans:
            with self.subTest(plan=plan):
                self.ctx.state["arch_config_handler"] = plan
                with self.assertRaisesRegex(ValueError, "Parsed disk plan must contain exactly one wiping modification"):
                    self.server.release_disk(self.ctx)
                self.assertEqual(self.cleanup_calls, [])

    def test_release_disk_rejects_divergent_or_absent_cleanup_device(self):
        self.server.validate(self.ctx)
        canonical = self.ctx.state["canonical_install_disk"]
        entry = types.SimpleNamespace(wipe=True, device=types.SimpleNamespace(device_info=types.SimpleNamespace(path=Path(canonical))))
        self.ctx.state["arch_config_handler"] = types.SimpleNamespace(
            config=types.SimpleNamespace(disk_config=types.SimpleNamespace(device_modifications=[entry]))
        )
        for bad_cleanup in ["/dev/sdb", None]:
            with self.subTest(cleanup=bad_cleanup):
                with patch.object(self.server.shared, "_install_disk", return_value=bad_cleanup):
                    with self.assertRaisesRegex(ValueError, "Parsed disk plan must contain exactly one wiping modification"):
                        self.server.release_disk(self.ctx)
                    self.assertEqual(self.cleanup_calls, [])
        self.ctx.state["canonical_install_disk"] = None
        with self.assertRaisesRegex(ValueError, "Parsed disk plan must contain exactly one wiping modification"):
            self.server.release_disk(self.ctx)
        self.assertEqual(self.cleanup_calls, [])

    def prepare_disk_release(self):
        self.server.validate(self.ctx)
        canonical = self.ctx.state["canonical_install_disk"]
        good_entry = types.SimpleNamespace(wipe=True, device=types.SimpleNamespace(device_info=types.SimpleNamespace(path=Path(canonical))))
        self.ctx.state["arch_config_handler"] = types.SimpleNamespace(
            config=types.SimpleNamespace(disk_config=types.SimpleNamespace(device_modifications=[good_entry]))
        )

    def test_release_disk_success_with_matching_parsed_plan(self):
        self.prepare_disk_release()
        self.server.release_disk(self.ctx)
        self.assertEqual(self.cleanup_calls, [self.ctx])
        self.assertEqual(self.cleanup_disk_seqs, [self.disk_seq])

    def test_disk_release_refuses_replacement_at_same_path(self):
        self.prepare_disk_release()
        self.disk_seq += 1
        with self.assertRaisesRegex(ValueError, "sequence changed"):
            self.server.release_disk(self.ctx)
        self.assertEqual(self.cleanup_calls, [])

    def test_disk_release_refuses_late_mount(self):
        self.prepare_disk_release()
        self.disk_children = [{"mountpoints": ["/srv/late-mount"]}]
        with self.assertRaisesRegex(ValueError, "unmounted writable whole disk"):
            self.server.release_disk(self.ctx)
        self.assertEqual(self.cleanup_calls, [])

    def test_partition_guard_rechecks_identity_after_release(self):
        self.prepare_disk_release()
        self.server.release_disk(self.ctx)
        self.disk_seq += 1
        with self.assertRaisesRegex(ValueError, "sequence changed"):
            self.ctx.state["pre_partition_check"]()

    def test_install_rejects_missing_disk_identity(self):
        self.disk_seq = None
        with self.assertRaisesRegex(ValueError, "kernel disk sequence"):
            self.server.validate(self.ctx)
        self.assertEqual(self.cleanup_calls, [])


class PasswordDialogueTests(unittest.TestCase):
    """Exercise the shipped Bash/Gum password dialog without any real secrets."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="omarchy-password-dialog-")
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.gum = self.directory / "gum"
        self.queue = self.directory / "queue.json"
        self.prompts = self.directory / "prompts.json"
        self.gum.write_text("""#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
if args[0] == 'input':
    if args[1] != '--password':
        raise SystemExit('Only private Gum password input is supported')
    header = args[args.index('--header') + 1]
elif args[0] == 'confirm':
    if '--default=false' not in args or 'Use Anyway' not in args or 'Choose Another' not in args:
        raise SystemExit('Weak confirmation must be explicitly opt-in')
    header = 'WEAK_CONFIRM: ' + args[-1]
else:
    raise SystemExit('Unexpected Gum action')
queue_path = Path(os.environ['MOCK_GUM_QUEUE'])
entries = json.loads(queue_path.read_text())
if not entries:
    raise SystemExit('Unexpected extra password prompt')
item = entries.pop(0)
queue_path.write_text(json.dumps(entries))
prompts_path = Path(os.environ['MOCK_GUM_PROMPTS'])
prompts = json.loads(prompts_path.read_text())
prompts.append(header)
prompts_path.write_text(json.dumps(prompts))
if item.get('cancel'):
    raise SystemExit(130)
if args[0] == 'confirm':
    if 'confirm' not in item:
        raise SystemExit('Missing confirmation fixture')
    raise SystemExit(0 if item['confirm'] else 1)
if 'answer' not in item:
    raise SystemExit('Expected password input fixture')
sys.stdout.write(item['answer'])
""")
        self.gum.chmod(0o700)
        source = (ROOT / "builder/server/configurator").read_text()
        self.assertIn("prompt_secret() {", source)
        self.assertIn("weak_password_reason() {", source)
        reason = "weak_password_reason() {" + source.split("weak_password_reason() {", 1)[1].split("\n}\n", 1)[0] + "\n}"
        prompt = "prompt_secret() {" + source.split("prompt_secret() {", 1)[1].split("\n}\n", 1)[0] + "\n}"
        self.function = reason + "\n\n" + prompt

    def attempt(self, answers, label="Administrator password (console and sudo)", confirmation="Confirm password"):
        self.queue.write_text(json.dumps(answers))
        self.prompts.write_text("[]")
        self.queue.chmod(0o600)
        env = dict(os.environ, PATH=str(self.directory) + os.pathsep + os.environ["PATH"],
                   MOCK_GUM_QUEUE=str(self.queue), MOCK_GUM_PROMPTS=str(self.prompts))
        script = (
            "set -euo pipefail\n" + self.function +
            "\nPASSWORD_REPLY=''\n" +
            f"prompt_secret {shlex.quote(label)} {shlex.quote(confirmation)}\n" +
            "[[ -n $PASSWORD_REPLY ]]\n" +
            "printf 'PASSWORD_DIALOG_ACCEPTED\n'\n"
        )
        return subprocess.run(["bash", "-c", script], env=env, text=True,
                              capture_output=True)

    def test_short_password_accepted_after_explicit_weak_confirmation(self):
        result = self.attempt([{'answer': 'short7!'}, {'answer': 'short7!'},
                               {'confirm': True}])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('PASSWORD_DIALOG_ACCEPTED', result.stdout)
        prompts = json.loads(self.prompts.read_text())
        self.assertEqual(len(prompts), 3)
        self.assertIn('8+ characters recommended', prompts[0])
        self.assertIn('WEAK_CONFIRM:', prompts[2])
        self.assertIn('fewer than 8 characters', prompts[2])
        self.assertIn('Are you sure', prompts[2])
        self.assertNotIn('short7!', str(prompts))
        self.assertEqual(json.loads(self.queue.read_text()), [])

    def test_declining_weak_password_restarts_only_password_entry(self):
        result = self.attempt([{'answer': 'short7!'}, {'answer': 'short7!'},
                               {'confirm': False}, {'answer': 'Safe-Long-Phrase!'},
                               {'answer': 'Safe-Long-Phrase!'}])
        self.assertEqual(result.returncode, 0, result.stderr)
        prompts = json.loads(self.prompts.read_text())
        self.assertEqual(len(prompts), 5)
        self.assertIn('Weak password declined', prompts[3])
        self.assertEqual(sum('WEAK_CONFIRM:' in p for p in prompts), 1)

    def test_common_password_longer_than_eight_also_warns(self):
        result = self.attempt([{'answer': 'password1234'},
                               {'answer': 'password1234'}, {'confirm': True}])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('common password pattern', json.loads(self.prompts.read_text())[2])

    def test_short_digits_trigger_warning(self):
        result = self.attempt([{'answer': '12345678901'},
                               {'answer': '12345678901'}, {'confirm': True}])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(json.loads(self.prompts.read_text())), 3)

    def test_nontrivial_eight_character_password_needs_no_weak_confirmation(self):
        result = self.attempt([{'answer': 'Rain7!Up'}, {'answer': 'Rain7!Up'}])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(json.loads(self.prompts.read_text())), 2)

    def test_mismatch_restarts_before_weak_warning(self):
        result = self.attempt([{'answer': 'short'}, {'answer': 'wrong'},
                               {'answer': 'short'}, {'answer': 'short'},
                               {'confirm': True}])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Passwords do not match', result.stderr)
        prompts = json.loads(self.prompts.read_text())
        self.assertEqual(len(prompts), 5)
        self.assertIn('Confirmation differs, please try again', prompts[2])
        self.assertIn('WEAK_CONFIRM:', prompts[-1])

    def test_luks_short_passphrase_can_be_approved(self):
        result = self.attempt([{'answer': 'tiny'}, {'answer': 'tiny'},
                               {'confirm': True}],
                              label='LUKS passphrase', confirmation='Confirm LUKS passphrase')
        self.assertEqual(result.returncode, 0, result.stderr)
        prompts = json.loads(self.prompts.read_text())
        self.assertEqual(len(prompts), 3)
        self.assertIn('LUKS passphrase', prompts[0])
        self.assertIn('fewer than 8 characters', prompts[2])

    def test_luks_decline_reasks_for_alternative(self):
        result = self.attempt([{'answer': 'tiny'}, {'answer': 'tiny'},
                               {'confirm': False}, {'answer': 'Unique+LUKS+Phrase'},
                               {'answer': 'Unique+LUKS+Phrase'}],
                              label='LUKS passphrase', confirmation='Confirm LUKS passphrase')
        self.assertEqual(result.returncode, 0, result.stderr)
        prompts = json.loads(self.prompts.read_text())
        self.assertEqual(len(prompts), 5)
        self.assertIn('Weak password declined', prompts[3])

    def test_cancel_administrator_input_exits_without_retries(self):
        result = self.attempt([{'cancel': True}])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Password entry cancelled', result.stderr)
        self.assertEqual(len(json.loads(self.prompts.read_text())), 1)

    def test_cancel_confirmation_does_not_retry(self):
        result = self.attempt([{'answer': 'eightplus'}, {'cancel': True}])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Password confirmation cancelled', result.stderr)
        self.assertEqual(len(json.loads(self.prompts.read_text())), 2)

    def test_empty_password_requires_a_nonempty_value(self):
        result = self.attempt([{'answer': ''}, {'answer': 'Rain7!Up'},
                               {'answer': 'Rain7!Up'}])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Password cannot be empty', result.stderr)
        prompts = json.loads(self.prompts.read_text())
        self.assertEqual(len(prompts), 3)
        self.assertIn('Password cannot be empty', prompts[1])

    def test_administrator_and_luks_use_same_retry_helper(self):
        source = (ROOT / "builder/server/configurator").read_text()
        self.assertIn("prompt_secret 'Administrator password (console and sudo)' 'Confirm password'", source)
        self.assertIn("prompt_secret 'LUKS passphrase' 'Confirm LUKS passphrase'", source)
        self.assertNotIn('Use at least 12 characters', source)

    def test_password_not_printed_in_success_or_error(self):
        secret = 'Unique_Test_Secret_12345!!'
        result = self.attempt([{'answer': secret}, {'answer': secret}])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(secret, result.stdout)
        self.assertNotIn(secret, result.stderr)
        self.assertIn('PASSWORD_DIALOG_ACCEPTED', result.stdout)



class DiskSignatureCleanupTests(unittest.TestCase):
    """Exercise the actual wipe helper with synthetic devices and mock commands."""

    def run_wipe(self, failure):
        script = (ROOT / "configs/airootfs/usr/local/bin/omarchy-iso-cleanup-disk").read_text()
        function = "release_and_wipe() {" + script.split("release_and_wipe() {", 1)[1].split("\n}\n", 1)[0] + "\n}"
        reread = "reread_disk() {" + script.split("reread_disk() {", 1)[1].split("\n}\n", 1)[0] + "\n}"
        shell = "\n".join((
            "set -uo pipefail", function, reread,
            'disk=/dev/fake-disk; disk_name=fake-disk; disk_seq=1',
            'partitions() { echo fake-disk1; }',
            'guard_server_disk() { :; }',
            'unuse() { :; }',
            'release_holders() { :; }',
            'wipefs() {',
            '  if [[ $FAIL == partition && $* == *fake-disk1* ]] || '
            '[[ $FAIL == disk && $* == *fake-disk && $* != *fake-disk1* ]]; then return 74; fi',
            '  echo "WIPED $*" >&2',
            '}',
            'blockdev() { echo "BLOCKDEV $*"; [[ $FAIL != reread || $1 != --rereadpt ]]; }',
            'if release_and_wipe && reread_disk; then echo CLEANUP_SUCCEEDED; else echo CLEANUP_REFUSED; fi',
        ))
        return subprocess.run(["bash", "-c", shell], capture_output=True, text=True,
                              env=dict(os.environ, FAIL=failure), check=True)

    def test_failure_on_partition_signature_wipe_refuses_cleanup(self):
        result = self.run_wipe("partition")
        self.assertIn("CLEANUP_REFUSED", result.stdout)
        self.assertNotIn("BLOCKDEV --rereadpt", result.stdout)
        self.assertIn("Could not erase old signatures on /dev/fake-disk1", result.stderr)

    def test_failure_on_whole_disk_signature_wipe_refuses_cleanup(self):
        result = self.run_wipe("disk")
        self.assertIn("CLEANUP_REFUSED", result.stdout)
        self.assertNotIn("BLOCKDEV --rereadpt", result.stdout)
        self.assertIn("Could not erase old signatures on /dev/fake-disk", result.stderr)

    def test_clean_signatures_and_reread_allow_cleanup(self):
        result = self.run_wipe("none")
        self.assertIn("CLEANUP_SUCCEEDED", result.stdout)
        self.assertIn("BLOCKDEV --rereadpt", result.stdout)

    def test_failed_partition_table_reread_refuses_cleanup(self):
        result = self.run_wipe("reread")
        self.assertIn("CLEANUP_REFUSED", result.stdout)



class InstallerLifecycleTests(unittest.TestCase):
    """Execute the shipped Bash wrapper against disposable command/file fixtures."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="omarchy-installer-lifecycle-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.live_root = self.root / "root"
        self.live_run = self.root / "run"
        self.work = self.root / "work"
        self.commands = self.root / "commands"
        self.state = self.live_run / "omarchy-install"
        for directory in (self.live_root, self.live_run, self.work, self.commands, self.state):
            directory.mkdir(parents=True, exist_ok=True)
        self.sensitive = [
            self.live_root / name for name in (
                "user_configuration.json", "user_credentials.json",
                "user_encrypt_installation.txt", "authorized_keys"
            )
        ] + [
            self.state / name for name in (
                "archinstall-user_configuration.json",
                "provisioning-user_credentials.json", "server-validated-first.json",
                "server-validated-second.json",
            )
        ]
        for path in self.sensitive:
            path.write_text("SYNTHETIC-NO-REAL-CREDENTIALS")
        self.external_key = self.root / "external-cidata-public-key"
        self.external_key.write_text("EXTERNAL-MEDIA-UNCHANGED")
        commands = {
            "tty": "printf '/dev/tty1\\n'",
            "cidata-load": "exit 0",
            "python": (
                "if [[ ${1:-} != -m || ${2:-} != orchestrator.main ]]; then exit 92; fi\n"
                "printf 'called\\n' >> \"$MOCK_ORCHESTRATOR_CALLS\"\n"
                "printf 'Simulated orchestrator only\\n'\n"
                "exit \"${MOCK_INSTALL_STATUS:-0}\""
            ),
            "gum": 'exit "${MOCK_GUM_STATUS:-1}"',
            "sync": ":",
            "systemctl": "printf '%s\\n' \"$*\" >> \"$MOCK_SYSTEMCTL_CALLS\"",
        }
        for name, body in commands.items():
            target = self.commands / name
            target.write_text("#!/bin/bash\n" + body + "\n")
            target.chmod(0o755)
        source = (ROOT / "builder/server/automated.sh").read_text()
        redirects = {
            "/usr/local/bin/omarchy-cidata-load": str(self.commands / "cidata-load"),
            "/usr/share/omarchy-iso": str(self.work),
            "/var/log/omarchy-install.log": str(self.root / "install.log"),
            "/run/omarchy-server-install-complete": str(self.live_run / "install-complete"),
            "/run/omarchy-server-installer.lock": str(self.live_run / "installer.lock"),
            "/run/omarchy-install": str(self.state),
            "/root/server-autoreboot": str(self.live_root / "server-autoreboot"),
            "/root/user_configuration.json": str(self.live_root / "user_configuration.json"),
            "/root/user_credentials.json": str(self.live_root / "user_credentials.json"),
            "/root/user_encrypt_installation.txt": str(self.live_root / "user_encrypt_installation.txt"),
            "/root/authorized_keys": str(self.live_root / "authorized_keys"),
            "/root/configurator": str(self.commands / "configurator"),
        }
        for old, new in sorted(redirects.items(), key=lambda item: len(item[0]), reverse=True):
            source = source.replace(old, new)
        self.script = self.root / "automated.sh"
        self.script.write_text(source)
        self.script.chmod(0o755)
        self.marker = self.live_run / "install-complete"
        self.orchestrator_calls = self.root / "orchestrator-calls"
        self.systemctl_calls = self.root / "systemctl-calls"

    def invoke(self, status=0, gum=1):
        environment = dict(os.environ,
            PATH=str(self.commands) + ":" + os.environ["PATH"],
            MOCK_ORCHESTRATOR_CALLS=str(self.orchestrator_calls),
            MOCK_SYSTEMCTL_CALLS=str(self.systemctl_calls),
            MOCK_INSTALL_STATUS=str(status), MOCK_GUM_STATUS=str(gum))
        return subprocess.run(["bash", str(self.script)], capture_output=True,
                              text=True, env=environment)

    def test_success_scrubs_only_live_owned_secrets_without_reboot(self):
        result = self.invoke(gum=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.marker.is_file())
        self.assertEqual(self.marker.read_text(), "completed\n")
        self.assertTrue(all(not path.exists() for path in self.sensitive))
        self.assertFalse(self.systemctl_calls.exists())
        self.assertEqual(self.external_key.read_text(), "EXTERNAL-MEDIA-UNCHANGED")
        self.assertEqual(self.orchestrator_calls.read_text(), "called\n")
        again = self.invoke()
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("already completed", again.stdout)
        self.assertEqual(self.orchestrator_calls.read_text(), "called\n")

    def test_failure_retains_retry_inputs_and_does_not_mark_success(self):
        failed = self.invoke(status=37)
        self.assertEqual(failed.returncode, 37, failed.stderr)
        self.assertFalse(self.marker.exists())
        self.assertTrue(all(path.is_file() for path in self.sensitive))
        self.assertFalse(self.systemctl_calls.exists())
        retried = self.invoke()
        self.assertEqual(retried.returncode, 0, retried.stderr)
        self.assertTrue(self.marker.exists())
        self.assertTrue(all(not path.exists() for path in self.sensitive))
        self.assertEqual(self.orchestrator_calls.read_text(), "called\ncalled\n")

    def test_autoreboot_only_after_secrets_are_removed(self):
        (self.live_root / "server-autoreboot").touch()
        result = self.invoke(gum=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.marker.exists())
        self.assertEqual(self.systemctl_calls.read_text(), "reboot\n")
        self.assertTrue(all(not path.exists() for path in self.sensitive))

    def test_interactive_reboot_yes_still_reboots(self):
        result = self.invoke(gum=0)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.systemctl_calls.read_text(), "reboot\n")

    def test_failed_cleanup_does_not_mark_or_reboot(self):
        blocking = self.sensitive[0]
        blocking.unlink()
        blocking.mkdir()
        result = self.invoke(gum=0)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.systemctl_calls.exists())
        self.assertTrue(blocking.is_dir())


if __name__ == "__main__":
    unittest.main()
