# SPDX-PackageName: turku-storage
# SPDX-PackageSupplier: Ryan Finnie <ryan@finnie.org>
# SPDX-PackageDownloadLocation: https://forge.colobox.com/rfinnie/turku-storage
# SPDX-FileCopyrightText: © 2015 Canonical Ltd.
# SPDX-FileCopyrightText: © 2015 Ryan Finnie <ryan@finnie.org>
# SPDX-License-Identifier: GPL-3.0-or-later

import copy
import datetime
import errno
import fcntl
import glob
import json
import logging
import os
import random
import re
import shutil
import socket
import sys
import time
import urllib.parse
import uuid

import requests

try:
    import systemd.daemon as systemd_daemon
except ImportError as e:
    systemd_daemon = e

try:
    import yaml
except ImportError as e:
    yaml = e


class RuntimeLock:
    filename = None
    fh = None

    def __init__(self, name=None, lock_dir=None):
        if name is None:
            if sys.argv[0]:
                name = os.path.basename(sys.argv[0])
            else:
                name = os.path.basename(__file__)
        if lock_dir is None:
            for dir in ("/run/lock", "/var/lock", "/run", "/var/run", "/tmp"):
                if os.path.exists(dir):
                    lock_dir = dir
                    break
            if lock_dir is None:
                raise FileNotFoundError("Suitable lock directory not found")
        filename = os.path.join(lock_dir, "{}.lock".format(name))

        # Do not set fh to self.fh until lockf/flush/etc all succeed
        fh = open(filename, "w")
        try:
            fcntl.lockf(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except IOError as e:
            if e.errno in (errno.EACCES, errno.EAGAIN):
                raise
        fh.write("%10s\n" % os.getpid())
        fh.flush()
        fh.seek(0)

        self.fh = fh
        self.filename = filename

    def close(self):
        if self.fh:
            self.fh.close()
            self.fh = None
            os.unlink(self.filename)

    def __del__(self):
        self.close()

    def __enter__(self):
        self.fh.__enter__()
        return self

    def __exit__(self, exc, value, tb):
        result = self.fh.__exit__(exc, value, tb)
        self.close()
        return result


def config_load_file(file):
    """Load and return a .json or (if available) .yaml configuration file"""
    with open(file) as f:
        try:
            if file.endswith(".yaml") and not isinstance(yaml, ImportError):
                return yaml.safe_load(f)
            else:
                return json.load(f)
        except Exception:
            raise ValueError("Error loading {}".format(file))


def dict_merge(s, m):
    """Recursively merge one dict into another."""
    if not isinstance(m, dict):
        return m
    out = copy.deepcopy(s)
    for k, v in list(m.items()):
        if k in out and isinstance(out[k], dict):
            out[k] = dict_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


# SPDX-SnippetBegin
# SPDX-SnippetName: safe_write from rf-pymods
# SPDX-SnippetComment: Revision 2026-05-14
# SPDX-SnippetComment: Originally from https://forge.colobox.com/rfinnie/rf-pymods
# SPDX-SnippetCopyrightText: © 2020 Ryan Finnie <ryan@finnie.org>
# SPDX-License-Identifier: MIT
def safe_write(file, **kwargs):
    """(Try to) safely write files with minimum collision possibility

    The returned filehandle object performs identically to a real open()
    filehandle, but is writing to a temporary file in the same
    directory, and will move the file into place after filehandle
    close or __exit__.

    By default, the temporary file is opened "x", which will resist
    filename guessing collisions and should raise FileExistsError if
    such a collision can occur.

    By default, if the file exists beforehand, file stats will attempt
    to be copied to the temporary file upon open, which in turn will be
    moved to the final file upon close.  Use preserve_stats=False to
    disable this behavior.  You may also change stats while the
    filehandle is open and they will be preserved upon close:

        with safe_write("foo") as f:
            os.fchmod(f.fileno(), 0o0600)
            os.fchown(f.fileno(), 1000, 1000)
    """

    def _sw_close(fh):
        if fh.closed:
            return
        fh._fh_close()
        os.rename(fh.name, fh.dest_name)
        setattr(fh, "name", fh.dest_name)

    preserve_stats = True
    if "preserve_stats" in kwargs:
        preserve_stats = bool(kwargs["preserve_stats"])
        del kwargs["preserve_stats"]
    if "mode" not in kwargs:
        kwargs["mode"] = "x"
    temp_name = "{}.tmp{}~".format(file, str(uuid.uuid4()))
    fh = open(temp_name, **kwargs)
    if preserve_stats and os.path.exists(file):
        shutil.copystat(file, temp_name)
    setattr(fh, "dest_name", file)
    setattr(fh, "_fh_close", fh.close)
    setattr(fh, "close", lambda: _sw_close(fh))
    return fh


# SPDX-SnippetEnd


def api_call(api_url, cmd, post_data, timeout=5, cert=None):
    """Turku API call client"""
    url = urllib.parse.urljoin(api_url + "/", cmd)
    headers = {"Accept": "application/json"}
    logging.debug("API request: {} {}".format(url, json.dumps(post_data, sort_keys=True, indent=4)))
    r = requests.post(url, json=post_data, headers=headers, timeout=timeout, cert=cert)
    r.raise_for_status()
    response_json = r.json()
    logging.debug("API response: {} {}".format(r.status_code, json.dumps(response_json, sort_keys=True, indent=4)))
    return response_json


def random_weighted(m):
    """Return a weighted random key."""
    total = sum(list(m.values()))
    if total <= 0:
        return random.choice(list(m.keys()))
    weighted = []
    tp = 0
    for k, v in list(m.items()):
        tp = tp + (float(v) / float(total))
        weighted.append((k, tp))
    r = random.random()
    for k, v in weighted:
        if r < v:
            return k


def load_config(config_dir):
    config = {}
    config_d = os.path.join(config_dir, "config.d")
    config_files = [
        os.path.join(config_d, fn)
        for fn in os.listdir(config_d)
        if (fn.endswith(".json") or (fn.endswith(".yaml") and not isinstance(yaml, ImportError)))
        and os.path.isfile(os.path.join(config_d, fn))
        and os.access(os.path.join(config_d, fn), os.R_OK)
    ]
    config_files.sort()
    for file in config_files:
        config = dict_merge(config, config_load_file(file))

    required_keys = ["name", "secret", "api_url", "volumes"]
    for k in required_keys:
        if k not in config:
            raise Exception("Incomplete config")

    if "accept_new_high_water_pct" not in config:
        config["accept_new_high_water_pct"] = 80

    for volume_name in config["volumes"]:
        if "path" not in config["volumes"][volume_name]:
            del config["volumes"][volume_name]
            continue
        if "accept_new" not in config["volumes"][volume_name]:
            config["volumes"][volume_name]["accept_new"] = True
        if "accept_new_high_water_pct" not in config["volumes"][volume_name]:
            config["volumes"][volume_name]["accept_new_high_water_pct"] = config["accept_new_high_water_pct"]

    if len(config["volumes"]) == 0:
        raise Exception("Incomplete config")

    if "log_file" not in config:
        if (not isinstance(systemd_daemon, ImportError)) and systemd_daemon.booted():
            config["log_file"] = "systemd"
        else:
            config["log_file"] = "syslog"
    if "lock_dir" not in config:
        for dir in ("/run/lock", "/var/lock", "/run", "/var/run", "/tmp"):
            if os.path.exists(dir):
                config["lock_dir"] = dir
                break
    if "var_dir" not in config:
        config["var_dir"] = "/var/lib/turku-storage"

    if "snapshot_mode" not in config:
        config["snapshot_mode"] = "link-dest"
    if "preserve_hard_links" not in config:
        config["preserve_hard_links"] = False

    if "ssh_ping_host" not in config:
        config["ssh_ping_host"] = socket.getfqdn()
    if "ssh_ping_port" not in config:
        config["ssh_ping_port"] = 22
    if "ssh_ping_user" not in config:
        config["ssh_ping_user"] = "root"
    if "ssh_ping_host_keys" not in config:
        config["ssh_ping_host_keys"] = []
        keys_glob = "/etc/ssh/ssh_host_*_key.pub"
        if "ssh_ping_host_keys_glob" in config:
            keys_glob = config["ssh_ping_host_keys_glob"]
        for pubkey in glob.glob(keys_glob):
            with open(pubkey) as f:
                config["ssh_ping_host_keys"].append(f.read().rstrip())
    if "authorized_keys_file" not in config:
        config["authorized_keys_file"] = os.path.expanduser("~{}/.ssh/authorized_keys".format(config["ssh_ping_user"]))
    if "authorized_keys_user" not in config:
        config["authorized_keys_user"] = config["ssh_ping_user"]
    if "authorized_keys_command" not in config:
        config["authorized_keys_command"] = "turku-storage-ping"
    if "api_client_cert" not in config:
        config["api_client_cert"] = None

    if "timezone" not in config:
        config["timezone"] = "UTC"
    if config["timezone"]:
        os.environ["TZ"] = config["timezone"]
    time.tzset()

    return config


def parse_snapshot_name(ss):
    # If a snapshot name matches one of these formats
    #     1424392089.43
    #     2015-02-20T03:20:36
    #     2015-02-20T03:21:18.152575
    # use it as a timestamp, otherwise ignore it
    if "save" in ss:
        raise ValueError("Excluded snapshot")
    if ss == "working":
        raise ValueError("Excluded snapshot")
    try:
        return datetime.datetime.strptime(ss, "%Y-%m-%dT%H:%M:%S.%f").astimezone()
    except ValueError:
        pass
    try:
        return datetime.datetime.strptime(ss, "%Y-%m-%dT%H:%M:%S").astimezone()
    except ValueError:
        pass
    try:
        return datetime.datetime.fromtimestamp(float(ss)).astimezone()
    except ValueError:
        pass
    raise ValueError("Unknown snapshot name format")


def get_latest_snapshot(snapshots):
    if len(snapshots) == 0:
        return None
    return sorted(snapshots, key=lambda x: x["sync_finish"])[-1]


def get_snapshots_from_dir(snapshots_dir):
    snapshots = []
    for snapshot_dir in snapshots_dir.iterdir():
        dir = snapshot_dir.parts[-1]
        if not snapshot_dir.is_dir():
            continue
        try:
            dir_time_parsed = parse_snapshot_name(dir)
        except ValueError:
            dir_time_parsed = None
        json_info_fn = snapshot_dir.parent.joinpath("{}.json".format(dir))
        if json_info_fn.is_file():
            with json_info_fn.open() as f:
                snapshot_info = json.load(f)
            snapshot_info["directory"] = snapshot_dir
            snapshot_info["info_file"] = json_info_fn
            if snapshot_info.get("sync_begin"):
                snapshot_info["sync_begin"] = datetime.datetime.fromisoformat(snapshot_info["sync_begin"])
            else:
                snapshot_info["sync_begin"] = None
            if snapshot_info.get("sync_finish"):
                snapshot_info["sync_finish"] = datetime.datetime.fromisoformat(snapshot_info["sync_finish"])
            else:
                snapshot_info["sync_finish"] = dir_time_parsed
            if not snapshot_info.get("name"):
                snapshot_info["name"] = dir
            if not snapshot_info.get("base"):
                snapshot_info["base"] = None
            if not snapshot_info["sync_finish"]:
                continue
            snapshots.append(snapshot_info)
        elif dir_time_parsed:
            snapshots.append(
                {
                    "name": dir,
                    "directory": snapshot_dir,
                    "info_file": None,
                    "sync_begin": None,
                    "sync_finish": dir_time_parsed,
                    "base": None,
                }
            )
    return snapshots


def get_snapshots_to_delete(retention, snapshots):
    now = datetime.datetime.now().astimezone()
    to_keep = []
    for ritem in retention.split(","):
        ritem = ritem.strip()
        r = re.findall(r"^earliest of (?:(\d+) )?(day|week|month)", ritem)
        if len(r) > 0:
            if r[0][0] == "":
                earliest_num = 1
            else:
                earliest_num = int(r[0][0])
            earliest_word = r[0][1]
            if earliest_word == "fortnight":
                earliest_word = "week"
                earliest_num = earliest_num * 2
            if earliest_word == "day":
                cutoff_time = now.replace(hour=0, minute=0, second=0, microsecond=0) - datetime.timedelta(days=(earliest_num - 1))
            elif earliest_word == "week":
                cutoff_time = now.replace(hour=0, minute=0, second=0, microsecond=0) - datetime.timedelta(
                    days=((now.weekday() + 1) % 7)
                )
                for i in range(earliest_num - 1):
                    cutoff_time = (cutoff_time - datetime.timedelta(weeks=1)).replace(
                        day=1, hour=0, minute=0, second=0, microsecond=0
                    )
            elif earliest_word == "month":
                cutoff_time = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
                for i in range(earliest_num - 1):
                    cutoff_time = (cutoff_time - datetime.timedelta(days=1)).replace(
                        day=1, hour=0, minute=0, second=0, microsecond=0
                    )
            else:
                cutoff_time = now.replace(hour=0, minute=0, second=0, microsecond=0) - datetime.timedelta(days=(earliest_num - 1))
            candidate_snapshot = None
            for snapshot in snapshots:
                if snapshot["sync_finish"] < cutoff_time:
                    continue
                if not candidate_snapshot:
                    candidate_snapshot = snapshot
                    continue
                if snapshot["sync_finish"] >= candidate_snapshot["sync_finish"]:
                    continue
                candidate_snapshot = snapshot
            if candidate_snapshot and candidate_snapshot not in to_keep:
                to_keep.append(candidate_snapshot)
        r = re.findall(r"^last (\d+) day", ritem)
        if len(r) > 0:
            last_days = int(r[0])
            cutoff_time = now - datetime.timedelta(days=last_days)
            for snapshot in snapshots:
                if snapshot["sync_finish"] < cutoff_time:
                    continue
                if snapshot not in to_keep:
                    to_keep.append(snapshot)
        r = re.findall(r"^last (\d+) snapshot", ritem)
        if len(r) > 0:
            last_snapshots = int(r[0])
            i = 0
            for snapshot in sorted(snapshots, key=lambda x: x["sync_finish"], reverse=True):
                i = i + 1
                if snapshot not in to_keep:
                    to_keep.append(snapshot)
                if i == last_snapshots:
                    break

    # If something went wrong and nothing was found to keep,
    # don't delete everything.
    if len(to_keep) == 0:
        return []

    to_delete = []
    for snapshot in snapshots:
        if snapshot not in to_keep:
            to_delete.append(snapshot)
    return to_delete
