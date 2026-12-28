import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from io import BytesIO
from urllib.request import HTTPRedirectHandler

from update_index import collect_index, download_json, get_download_count, update


def plugin(internal, repository):
    return {
        "InternalName": internal, "Name": internal, "AssemblyVersion": "1.2.3",
        "DalamudApiLevel": 15,
        "RepoUrl": f"https://github.com/pearl-eye/{repository}",
        "DownloadLinkInstall": f"https://github.com/pearl-eye/{repository}/releases/download/v1.2.3/latest.zip",
    }


def source(name):
    return {"name": name, "repository": f"pearl-eye/{name}", "manifestUrl": f"https://example.com/{name}.json"}


def release(assets, **kwargs):
    return {"draft": False, "assets": assets, **kwargs}


def asset(name="latest.zip", count=0, identifier=1):
    return {"name": name, "download_count": count, "id": identifier}


def release_url(repository, page=1):
    return f"https://api.github.com/repos/{repository}/releases?per_page=100&page={page}"


class IndexTests(unittest.TestCase):
    def test_sync_picks_up_revised_release_text_at_the_same_version(self):
        registry = source("First")
        manifest = dict(plugin("First", "First"), Description="旧说明", Punchline="旧简介")
        feeds = {registry["manifestUrl"]: [manifest],
                 release_url("pearl-eye/First"): [release([asset(count=7)])]}
        with tempfile.TemporaryDirectory() as folder:
            sources = Path(folder) / "sources.json"
            output = Path(folder) / "repo.json"
            sources.write_text(json.dumps([registry]), encoding="utf-8")
            update(sources, output, feeds.__getitem__)
            manifest.update(Description="新说明", Punchline="新简介")
            update(sources, output, feeds.__getitem__)
            entry, = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(entry["Description"], "新说明")
            self.assertEqual(entry["Punchline"], "新简介")
            self.assertEqual(entry["DownloadCount"], 7)

    def test_multiple_plugins_keep_independent_package_locations(self):
        sources = [source("First"), source("Second")]
        feeds = {sources[0]["manifestUrl"]: [plugin("First", "RepoOne")],
                 sources[1]["manifestUrl"]: [plugin("Second", "RepoTwo")],
                 release_url("pearl-eye/RepoOne"): [release([asset(count=7)])],
                 release_url("pearl-eye/RepoTwo"): [release([asset(count=19)])]}
        index = collect_index(sources, feeds.__getitem__)
        self.assertEqual([x["InternalName"] for x in index], ["First", "Second"])
        self.assertIn("/RepoOne/", index[0]["DownloadLinkInstall"])
        self.assertIn("/RepoTwo/", index[1]["DownloadLinkInstall"])
        self.assertEqual([x["DownloadCount"] for x in index], [7, 19])

    def test_duplicate_or_failed_source_never_replaces_existing_index(self):
        sources = [source("First"), source("Second")]
        for fail in (False, True):
            with self.subTest(failed_download=fail), tempfile.TemporaryDirectory() as folder:
                registry = Path(folder) / "sources.json"
                output = Path(folder) / "repo.json"
                registry.write_text(json.dumps(sources))
                output.write_text('[{"existing":"preserve me"}]\n')
                original = output.read_bytes()

                def fetch(url):
                    if url.startswith("https://api.github.com/"):
                        return [release([asset(count=5)])]
                    if fail and url == sources[1]["manifestUrl"]:
                        raise OSError("download unavailable")
                    return [plugin("SamePlugin", "One")]

                with self.assertRaises((ValueError, OSError)):
                    update(registry, output, fetch)
                self.assertEqual(output.read_bytes(), original)

    def test_installation_state_is_not_published(self):
        manifest = plugin("First", "First")
        manifest.update(InstalledFromUrl="old-source", WorkingPluginId="local-id", Disabled=True)
        result = collect_index([source("First")], lambda url:
                               [release([asset()])] if url.startswith("https://api.github.com/") else [manifest])[0]
        self.assertNotIn("InstalledFromUrl", result)
        self.assertNotIn("WorkingPluginId", result)
        self.assertNotIn("Disabled", result)
        self.assertEqual(manifest["InstalledFromUrl"], "old-source")

    def test_historical_and_prerelease_downloads_exclude_metadata_drafts_and_duplicates(self):
        item = plugin("First", "First")
        item["DownloadLinkTesting"] = item["DownloadLinkInstall"]
        feeds = {
            source("First")["manifestUrl"]: [item],
            release_url("pearl-eye/First"): [
                release([asset(count=2), asset("repo.json", 100, 2), asset("source.zip", 90, 3)]),
                release([asset(count=5, identifier=4)], prerelease=True),
                release([asset(count=50, identifier=5)], draft=True),
                release([asset(count=2)]),
            ],
        }
        result = collect_index([source("First")], feeds.__getitem__)
        self.assertEqual(result[0]["DownloadCount"], 7)

    def test_shared_repository_keeps_plugin_counts_separate_and_caches_pages(self):
        first, second = plugin("First", "Packages"), plugin("Second", "Packages")
        first["DownloadLinkInstall"] = first["DownloadLinkInstall"].replace("latest.zip", "First.zip")
        second["DownloadLinkInstall"] = second["DownloadLinkInstall"].replace("latest.zip", "Second.zip")
        calls = []

        def fetch(url):
            calls.append(url)
            if url == source("Collection")["manifestUrl"]:
                return [first, second]
            return [release([asset("First.zip", 11), asset("Second.zip", 23, 2)])]

        result = collect_index([source("Collection")], fetch)
        self.assertEqual([x["DownloadCount"] for x in result], [11, 23])
        self.assertEqual(calls.count(release_url("pearl-eye/Packages")), 1)

    def test_pagination_is_complete(self):
        pages = {
            release_url("pearl-eye/First"): [release([asset(count=1, identifier=i)]) for i in range(100)],
            release_url("pearl-eye/First", 2): [release([asset(count=7, identifier=101)])],
        }
        self.assertEqual(get_download_count("pearl-eye/First", ["latest.zip"], pages.__getitem__), 107)

    def test_versioned_asset_overrides_are_per_plugin(self):
        registry = source("Collection")
        registry["downloadStats"] = {
            "First": {"repository": "pearl-eye/Packages", "assetPatterns": ["First-v*.zip"],
                      "previousDownloads": 100},
            "Second": {"repository": "pearl-eye/Packages", "assetPatterns": ["Second-v*.zip"]},
        }
        feeds = {
            registry["manifestUrl"]: [plugin("First", "First"), plugin("Second", "Second")],
            release_url("pearl-eye/Packages"): [release([
                asset("First-v1.zip", 5), asset("First-v2.zip", 7, 2), asset("Second-v1.zip", 30, 3)
            ])],
        }
        result = collect_index([registry], feeds.__getitem__)
        self.assertEqual([x["DownloadCount"] for x in result], [112, 30])

    def test_single_plugin_frozen_downloads_are_added_to_current_repository(self):
        registry = source("Migrated")
        rule = {"repository": "pearl-eye/NewRepo", "assetPatterns": ["latest.zip"],
                "previousDownloads": 73}
        registry["downloadStats"] = rule
        feeds = {
            registry["manifestUrl"]: [plugin("First", "NewRepo")],
            release_url("pearl-eye/NewRepo"): [
                release([asset(count=4)]),
                release([asset(count=9, identifier=2)], prerelease=True),
            ],
        }
        item = collect_index([registry], feeds.__getitem__)[0]
        self.assertEqual(item["DownloadCount"], 86)
        self.assertNotIn("previousDownloads", item)
        self.assertEqual(rule["previousDownloads"], 73)

    def test_download_history_preserves_deleted_zip_counts_without_double_counting(self):
        registry = source("First")
        registry["downloadStats"] = {
            "repository": "pearl-eye/First", "assetPatterns": ["latest.zip"],
            "previousDownloads": 107,
        }
        manifest = plugin("First", "First")
        url = release_url("pearl-eye/First")
        feeds = {
            registry["manifestUrl"]: [manifest],
            url: [release([asset(count=9), asset("repo.json", 500, 3)]),
                  release([asset(count=20, identifier=4)], draft=True)],
        }
        with tempfile.TemporaryDirectory() as folder:
            source_path, output, history = [Path(folder) / name for name in
                                            ("sources.json", "repo.json", "download-history.json")]
            source_path.write_text(json.dumps([registry]), encoding="utf-8")

            def sync(expected):
                self.assertEqual(update(source_path, output, feeds.__getitem__,
                                        history_path=history), 0)
                self.assertEqual(json.loads(output.read_text())[0]["DownloadCount"], expected)
                self.assertEqual(json.loads(history.read_text())["counts"]["First"], expected)

            sync(116)
            # The same old asset appears on two releases/pages; it must be counted once.
            feeds[url] = [release([asset(count=12), asset(count=3, identifier=2)]),
                          release([asset(count=12), asset("icon.png", 700, 5)])]
            sync(122)
            # The cleanup deletes asset 1, but its last observed count is durable.
            feeds[url] = [release([asset(count=5, identifier=2)])]
            sync(124)
            # Even a repeated run or temporarily lower count must not double count or reset.
            feeds[url] = [release([asset(count=4, identifier=2)])]
            sync(124)
            data = json.loads(history.read_text())
            self.assertEqual(data["assets"]["pearl-eye/first"], {
                "1": {"name": "latest.zip", "download_count": 12},
                "2": {"name": "latest.zip", "download_count": 5},
            })
            self.assertEqual(update(source_path, output, feeds.__getitem__, check=True,
                                    history_path=history), 0)
            before = (output.read_bytes(), history.read_bytes())
            feeds[url] = []
            with self.assertRaisesRegex(ValueError, "no published ZIP asset"):
                update(source_path, output, feeds.__getitem__, history_path=history)
            self.assertEqual((output.read_bytes(), history.read_bytes()), before)

    def test_download_history_separates_matching_zip_patterns_across_plugins(self):
        first, second = plugin("First", "Packages"), plugin("Second", "Packages")
        first["DownloadLinkInstall"] = first["DownloadLinkInstall"].replace("latest.zip", "First.zip")
        second["DownloadLinkInstall"] = second["DownloadLinkInstall"].replace("latest.zip", "Second.zip")
        registry = source("Collection")
        url = release_url("pearl-eye/Packages")
        feeds = {registry["manifestUrl"]: [first, second],
                 url: [release([asset("First.zip", 10), asset("Second.zip", 20, 2)])]}
        history = {}
        self.assertEqual([x["DownloadCount"] for x in collect_index([registry], feeds.__getitem__, history=history)], [10, 20])
        feeds[url] = [release([asset("First.zip", 3, 3), asset("Second.zip", 5, 4)])]
        self.assertEqual([x["DownloadCount"] for x in collect_index([registry], feeds.__getitem__, history=history)], [13, 25])

    def test_invalid_download_history_fails_without_replacing_index(self):
        registry = source("First")
        with tempfile.TemporaryDirectory() as folder:
            source_path, output, history = [Path(folder) / name for name in
                                            ("sources.json", "repo.json", "download-history.json")]
            source_path.write_text(json.dumps([registry]))
            output.write_text("previous index")
            history.write_text(json.dumps({"schemaVersion": 1, "assets": {
                "pearl-eye/first": {"1": {"name": "latest.zip", "download_count": -1}}
            }}))
            with self.assertRaisesRegex(ValueError, "Invalid download-history asset fields"):
                update(source_path, output, lambda _: self.fail("No network fetch expected"), history_path=history)
            self.assertEqual(output.read_text(), "previous index")

    def test_previous_downloads_defaults_to_zero_and_accepts_explicit_zero(self):
        for extra in ({}, {"previousDownloads": 0}):
            with self.subTest(extra=extra):
                registry = source("First")
                registry["downloadStats"] = {
                    "repository": "pearl-eye/First", "assetPatterns": ["latest.zip"], **extra,
                }
                feeds = {
                    registry["manifestUrl"]: [plugin("First", "First")],
                    release_url("pearl-eye/First"): [release([asset(count=7)])],
                }
                self.assertEqual(collect_index([registry], feeds.__getitem__)[0]["DownloadCount"], 7)

    def test_invalid_download_baselines_and_unknown_rule_fields_are_rejected(self):
        valid = {"repository": "pearl-eye/First", "assetPatterns": ["latest.zip"]}
        invalid_rules = [
            {**valid, "previousDownloads": value}
            for value in (-1, True, False, 1.5, "10", None, [], {})
        ]
        invalid_rules.extend((
            {**valid, "previousDownloads": 7, "unknown": 1},
            {"repository": "pearl-eye/First", "previousDownloads": 7},
            {"assetPatterns": ["latest.zip"], "previousDownloads": 7},
        ))
        for rule in invalid_rules:
            for keyed in (False, True):
                with self.subTest(rule=rule, keyed=keyed):
                    registry = source("First")
                    registry["downloadStats"] = {"First": rule} if keyed else rule

                    def fetch(url):
                        self.assertEqual(url, registry["manifestUrl"], "Invalid rules must fail before API access")
                        return [plugin("First", "First")]

                    with self.assertRaises(ValueError):
                        collect_index([registry], fetch)

    def test_no_matching_package_or_api_failure_preserves_index(self):
        for response in ([release([asset("repo.json", 50)])], OSError("GitHub API unavailable")):
            with self.subTest(response=response), tempfile.TemporaryDirectory() as folder:
                registry, output = Path(folder) / "sources.json", Path(folder) / "repo.json"
                configured_source = source("First")
                configured_source["downloadStats"] = {
                    "repository": "pearl-eye/First", "assetPatterns": ["latest.zip"],
                    "previousDownloads": 88,
                }
                registry.write_text(json.dumps([configured_source]))
                output.write_text('[{"DownloadCount":88}]\n')
                original = output.read_bytes()

                def fetch(url):
                    if not url.startswith("https://api.github.com/"):
                        return [plugin("First", "First")]
                    if isinstance(response, Exception):
                        raise response
                    return response

                with self.assertRaises((ValueError, OSError)):
                    update(registry, output, fetch)
                self.assertEqual(output.read_bytes(), original)

    def test_real_zero_is_valid_and_overlapping_patterns_do_not_double_count(self):
        self.assertEqual(get_download_count("pearl-eye/First", ["latest.zip"],
                                           lambda url: [release([asset(count=0)])]), 0)
        self.assertEqual(get_download_count("pearl-eye/First", ["First-*.zip", "First-v2.zip"],
                                           lambda url: [release([asset("First-v2.zip", 9)])]), 9)

    def test_token_is_only_sent_to_github_api_and_not_forwarded_on_redirect(self):
        requests = []

        def open_request(request, timeout):
            requests.append(request)
            return BytesIO(b"[]")

        with patch.dict("os.environ", {"GH_TOKEN": "not-a-real-token"}), patch("update_index.urlopen", open_request):
            download_json("https://api.github.com/repos/pearl-eye/First/releases")
            download_json("https://github.com/pearl-eye/First/releases/latest/download/repo.json")
        self.assertEqual(requests[0].get_header("Authorization"), "Bearer not-a-real-token")
        self.assertIsNone(requests[1].get_header("Authorization"))
        redirected = HTTPRedirectHandler().redirect_request(
            requests[0], None, 302, "Found", {}, "https://example.com/redirected"
        )
        self.assertIsNone(redirected.get_header("Authorization"))


class UpstreamVersionTests(unittest.TestCase):
    upstream_url = "https://example.com/upstream.json"

    def registry(self, name="First"):
        return {**source(name), "upstreamManifestUrl": self.upstream_url}

    def assert_rejected_without_replacing_index(self, upstream, manifest=None, error=ValueError, message=None):
        registry = self.registry()
        manifest = plugin("First", "First") if manifest is None else manifest
        with tempfile.TemporaryDirectory() as folder:
            sources_path, output = Path(folder) / "sources.json", Path(folder) / "repo.json"
            sources_path.write_text(json.dumps([registry]))
            original = b'[{"InternalName":"First","AssemblyVersion":"old","DownloadCount":88}]\n'
            output.write_bytes(original)

            def fetch(url):
                if url == registry["manifestUrl"]:
                    return [manifest]
                if url == self.upstream_url:
                    if isinstance(upstream, Exception):
                        raise upstream
                    return upstream
                self.fail(f"Version validation must fail before requesting download statistics: {url}")

            with self.assertRaisesRegex(error, message or ".*"):
                update(sources_path, output, fetch)
            self.assertEqual(output.read_bytes(), original)

    def test_matching_object_manifest_keeps_exact_version_and_fork_download_link(self):
        registry = self.registry()
        manifest = plugin("First", "First")
        original = dict(manifest)
        feeds = {
            registry["manifestUrl"]: [manifest],
            self.upstream_url: {"InternalName": "First", "AssemblyVersion": "1.2.3"},
            release_url("pearl-eye/First"): [release([asset(count=7)])],
        }
        item = collect_index([registry], feeds.__getitem__)[0]
        self.assertEqual(item["AssemblyVersion"], "1.2.3")
        self.assertEqual(item["DownloadLinkInstall"], manifest["DownloadLinkInstall"])
        self.assertEqual(item["DownloadCount"], 7)
        self.assertNotIn("upstreamManifestUrl", item)
        self.assertEqual(manifest, original)

    def test_shared_upstream_array_matches_internal_names_and_is_fetched_once(self):
        registries = [self.registry("First"), self.registry("Second")]
        first, second = plugin("First", "First"), plugin("Second", "Second")
        second["AssemblyVersion"] = "2.0.0.29"
        feeds = {
            registries[0]["manifestUrl"]: [first],
            registries[1]["manifestUrl"]: [second],
            self.upstream_url: [
                {"InternalName": "Other", "AssemblyVersion": "99.0-preview"},
                {"InternalName": "Second", "AssemblyVersion": "2.0.0.29"},
                {"InternalName": "First", "AssemblyVersion": "1.2.3"},
            ],
            release_url("pearl-eye/First"): [release([asset(count=1)])],
            release_url("pearl-eye/Second"): [release([asset(count=2)])],
        }
        calls = []

        def fetch(url):
            calls.append(url)
            return feeds[url]

        items = collect_index(registries, fetch)
        self.assertEqual([item["AssemblyVersion"] for item in items], ["1.2.3", "2.0.0.29"])
        self.assertEqual(calls.count(self.upstream_url), 1)

    def test_lagging_version_warns_and_allows_index_update(self):
        registries = [self.registry("First"), source("Second")]
        first = plugin("First", "First")
        first["AssemblyVersion"] = "1.0.0.29"
        second = plugin("Second", "Second")
        feeds = {
            registries[0]["manifestUrl"]: [first],
            registries[1]["manifestUrl"]: [second],
            self.upstream_url: {"InternalName": "First", "AssemblyVersion": "1.0.0.48"},
            release_url("pearl-eye/First"): [release([asset(count=6)])],
            release_url("pearl-eye/Second"): [release([asset(count=12)])],
        }
        warnings = []
        items = collect_index(registries, feeds.__getitem__, warn=warnings.append)
        self.assertEqual([item["AssemblyVersion"] for item in items], ["1.0.0.29", "1.2.3"])
        self.assertEqual([item["DownloadCount"] for item in items], [6, 12])
        self.assertEqual(len(warnings), 1)
        self.assertIn("First: AssemblyVersion 1.0.0.29 lags behind upstream 1.0.0.48", warnings[0])

    def test_default_warning_outputs_github_actions_annotation(self):
        registry = self.registry()
        manifest = plugin("First", "First")
        manifest["AssemblyVersion"] = "1.2.2"
        feeds = {
            registry["manifestUrl"]: [manifest],
            self.upstream_url: {"InternalName": "First", "AssemblyVersion": "1.2.3"},
            release_url("pearl-eye/First"): [release([asset(count=3)])],
        }
        with patch("builtins.print") as mock_print:
            items = collect_index([registry], feeds.__getitem__)
        self.assertEqual(items[0]["AssemblyVersion"], "1.2.2")
        mock_print.assert_called_once()
        self.assertTrue(mock_print.call_args.args[0].startswith("::warning::"))
        self.assertIn("1.2.2 lags behind upstream 1.2.3", mock_print.call_args.args[0])

    def test_higher_version_warns_and_keeps_the_fork_release(self):
        registry = self.registry()
        for version in ("7.5.6.2", "7.5.10.0", "7.6.0.0", "8.0.0.0"):
            with self.subTest(version=version):
                manifest = plugin("First", "First")
                manifest["AssemblyVersion"] = version
                feeds = {
                    registry["manifestUrl"]: [manifest],
                    self.upstream_url: {"InternalName": "First", "AssemblyVersion": "7.5.6.1"},
                    release_url("pearl-eye/First"): [release([asset(count=7)])],
                }
                warnings = []
                item, = collect_index([registry], feeds.__getitem__, warn=warnings.append)
                self.assertEqual(item["AssemblyVersion"], version)
                self.assertEqual(item["DownloadCount"], 7)
                self.assertEqual(warnings, [f"First: AssemblyVersion {version} is ahead of upstream 7.5.6.1"])

    def test_equivalent_version_with_different_format_preserves_index(self):
        upstream = {"InternalName": "First", "AssemblyVersion": "1.2.3"}
        for version in ("1.2.3.0", "1.02.3"):
            with self.subTest(version=version):
                manifest = plugin("First", "First")
                manifest["AssemblyVersion"] = version
                self.assert_rejected_without_replacing_index(
                    upstream, manifest, message="differs in format from upstream"
                )

    def test_missing_plugin_in_upstream_preserves_index(self):
        self.assert_rejected_without_replacing_index(
            {"InternalName": "Other", "AssemblyVersion": "1.2.3"},
            message="missing from the upstream manifest",
        )

    def test_duplicate_upstream_internal_names_preserve_index(self):
        first = {"InternalName": "First", "AssemblyVersion": "1.2.3"}
        for duplicate_name in ("First", "FIRST"):
            with self.subTest(duplicate=duplicate_name):
                self.assert_rejected_without_replacing_index(
                    [first, {**first, "InternalName": duplicate_name}],
                    message="Duplicate upstream InternalName",
                )

    def test_invalid_upstream_documents_preserve_index(self):
        invalid_documents = (
            None,
            "not a manifest",
            ["not a plugin"],
            {},
            {"InternalName": "Bad/Name", "AssemblyVersion": "1.2.3"},
            {"InternalName": "First"},
            {"InternalName": "First", "AssemblyVersion": 29},
            {"InternalName": "First", "AssemblyVersion": "1.2.3-cn"},
        )
        for document in invalid_documents:
            with self.subTest(document=document):
                self.assert_rejected_without_replacing_index(document)

    def test_upstream_download_failure_preserves_index(self):
        self.assert_rejected_without_replacing_index(
            OSError("upstream unavailable"), error=OSError, message="upstream unavailable"
        )

    def test_configured_upstream_url_requires_https_without_credentials(self):
        for url in ("http://example.com/upstream.json", "https://name:password@example.com/upstream.json", None):
            with self.subTest(url=url):
                registry = self.registry()
                registry["upstreamManifestUrl"] = url
                calls = []

                def fetch(request_url):
                    calls.append(request_url)
                    self.assertEqual(request_url, registry["manifestUrl"])
                    return [plugin("First", "First")]

                with self.assertRaisesRegex(ValueError, "upstreamManifestUrl must be an HTTPS URL"):
                    collect_index([registry], fetch)
                self.assertEqual(calls, [registry["manifestUrl"]])


if __name__ == "__main__":
    unittest.main()
