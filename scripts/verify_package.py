"""Check for an existing commit tag when the registry cannot resolve its manifest."""
import json
import os
import re
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def require_missing(repo, revision):
    if repo != "sgorman71/music-upgrader" or not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("Unexpected repository or commit")
    endpoint = "https://api.github.com/users/sgorman71/packages/container/music-upgrader/versions"
    page = 1
    while True:
        request = Request(f"{endpoint}?per_page=100&page={page}")
        request.add_unredirected_header("Authorization", "Bearer " + os.environ["GH_TOKEN"])
        try:
            with urlopen(request, timeout=20) as response:
                versions = json.load(response)
        except HTTPError as exc:
            if page == 1 and exc.code == 404:
                print("Package not listed for this repository. Registry permissions still apply.")
                return
            raise
        if not isinstance(versions, list):
            raise ValueError("Malformed container version list")
        for item in versions:
            tags = item["metadata"]["container"]["tags"]
            if not isinstance(tags, list) or "sha-" + revision in tags:
                raise ValueError("Cannot publish over an existing or ambiguous tag")
        if len(versions) < 100:
            return
        page += 1


if __name__ == "__main__":
    require_missing(os.environ["GITHUB_REPOSITORY"], os.environ["REVISION"])
