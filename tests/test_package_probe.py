import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from scripts.verify_package import require_missing


REPO = "sgorman71/music-upgrader"
SHA = "1" * 40


def page(tags):
    return io.BytesIO(json.dumps([{"metadata": {"container": {"tags": [t]}}} for t in tags]).encode())


@patch.dict("os.environ", {"GH_TOKEN": "fixture"})
@patch("scripts.verify_package.urlopen")
class PackageTests(unittest.TestCase):
    def test_package_absent(self, fetch):
        fetch.side_effect = HTTPError("", 404, "", {}, None)
        require_missing(REPO, SHA)

    def test_denied(self, fetch):
        fetch.side_effect = HTTPError("", 403, "", {}, None)
        with self.assertRaises(HTTPError):
            require_missing(REPO, SHA)

    def test_existing_tag_on_later_page(self, fetch):
        fetch.side_effect = [page(["other"] * 100), page(["sha-" + SHA])]
        with self.assertRaises(ValueError):
            require_missing(REPO, SHA)

    def test_tag_absent(self, fetch):
        fetch.return_value = page(["other"])
        require_missing(REPO, SHA)

    def test_invalid_inputs(self, fetch):
        with self.assertRaises(ValueError):
            require_missing(REPO, "latest")
        fetch.assert_not_called()
