import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


def build(bid, status="SUCCESS", passed=100, skipped=10, failures=None):
    return {
        "py/object": "__main__.Build",
        "id": bid,
        "url": f"https://ci.example/job/x/{bid}",
        "status": status,
        "tests_passed": passed,
        "tests_failed": len(failures or {}),
        "tests_skipped": skipped,
        "failures": failures or {},
    }


def failure(name, builds, permanent=False, urls=None):
    return {
        "py/object": "__main__.Failure",
        "name": name,
        "permanent": permanent,
        "bugzilla": None,
        "builds": builds,
        "artifact_urls": urls or {},
    }


def cache_doc(builds):
    return json.dumps({"py/tuple": [builds]})


CONF_JS = """
var projects = [
  {
    project:"beaker-NetworkManager-main-veth-rhel10.x-upstream",
    name:"main-rhel10.x",
    os:"RedHat CI",
    id:"0",
  },
  {
    project:"beaker-NetworkManager-1.54.el9-veth-rhel9.9-upstream",
    name:"1.54.el9-rhel9.9",
    os:"RedHat CI",
    id:"1",
  },
  {
    project:"NetworkManager-1.54-c9s",
    name:"1.54-c9s",
    os:"CentOS CI",
    id:"2",
  },
  {
    project:"beaker-NetworkManager-1.56-veth-fedora44-upstream",
    name:"1.56-fedora44",
    os:"Fedora CI",
    id:"3",
  },
];
"""
