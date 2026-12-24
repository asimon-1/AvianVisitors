import contextlib
import hashlib
import importlib.util
import io
import json
import pathlib
import sys
import tempfile
import types
import unittest
from datetime import UTC, datetime
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
FRAME = ROOT / "frame"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FrameBirdWeatherTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.birdweather = load_module(
            "frame_birdweather_test", FRAME / "birdweather.py"
        )

    def setUp(self):
        self.birdweather._drawable = None

    def dims_fixture(self, names):
        temp = tempfile.TemporaryDirectory()
        root = pathlib.Path(temp.name)
        (root / "dims.json").write_text(
            json.dumps({name: {} for name in names}), encoding="utf-8"
        )
        apt = root / "apt.js"
        apt.write_text("", encoding="utf-8")
        self.addCleanup(temp.cleanup)
        return str(apt)

    def test_station_id_accepts_only_canonical_public_ids(self):
        station_id = self.birdweather.station_id
        self.assertEqual(station_id("1"), "1")
        self.assertEqual(station_id(2147483647), "2147483647")
        for value in (
            None,
            "",
            0,
            -1,
            True,
            1.5,
            "01",
            " 1",
            "1 ",
            "https://app.birdweather.com/stations/1",
            "token-1",
            "1) { id }",
            "2147483648",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                station_id(value)

    def test_exact_station_query_uses_variables_and_validates_identity(self):
        seen = {}

        def fake_graphql(query, timeout, variables=None, strict=False):
            seen.update(
                query=query, timeout=timeout, variables=variables, strict=strict
            )
            return {
                "data": {
                    "station": {"id": "314"},
                    "topSpecies": [
                        {
                            "count": 2,
                            "species": {
                                "commonName": "House Sparrow",
                                "scientificName": "Passer domesticus",
                            },
                        },
                        {
                            "count": 8,
                            "species": {
                                "commonName": "American Crow",
                                "scientificName": "Corvus brachyrhynchos",
                            },
                        },
                    ],
                }
            }

        with mock.patch.object(self.birdweather, "_graphql", side_effect=fake_graphql):
            rows = self.birdweather.top_species_for_station(
                "314", days=7, limit=60, timeout=9
            )
        self.assertEqual([row["n"] for row in rows], [8, 2])
        self.assertTrue(seen["strict"])
        self.assertEqual(seen["timeout"], 9)
        self.assertEqual(
            seen["variables"],
            {
                "stationId": "314",
                "stationIds": ["314"],
                "period": {"count": 7, "unit": "day"},
                "limit": 60,
            },
        )
        self.assertNotIn("314", seen["query"])
        self.assertNotIn("ne:", seen["query"])
        self.assertNotIn("sw:", seen["query"])

    def test_station_response_shape_is_fail_closed(self):
        cases = (
            {"data": {"station": None, "topSpecies": []}},
            {"data": {"station": {"id": "315"}, "topSpecies": []}},
            {"data": {"station": {"id": "314"}, "topSpecies": {}}},
            {"data": {"station": {"id": "314"}, "topSpecies": [None]}},
            {
                "data": {
                    "station": {"id": "314"},
                    "topSpecies": [
                        {"count": 0, "species": {"scientificName": "Passer domesticus"}}
                    ],
                }
            },
            {
                "data": {
                    "station": {"id": "314"},
                    "topSpecies": [{"count": 1, "species": {"scientificName": ""}}],
                }
            },
        )
        for payload in cases:
            with (
                self.subTest(payload=payload),
                mock.patch.object(self.birdweather, "_graphql", return_value=payload),
                self.assertRaises(self.birdweather.BirdWeatherError),
            ):
                self.birdweather.top_species_for_station("314")

    def test_valid_station_with_no_detections_is_an_empty_success(self):
        payload = {"data": {"station": {"id": 314}, "topSpecies": []}}
        with mock.patch.object(self.birdweather, "_graphql", return_value=payload):
            self.assertEqual(self.birdweather.top_species_for_station(314), [])

    def test_station_mode_filters_art_without_geographic_fallback(self):
        apt = self.dims_fixture(("passer-domesticus", "corvus-brachyrhynchos"))
        rows = [
            {"sci": "Missing bird", "com": "Missing", "n": 20},
            {"sci": "Corvus brachyrhynchos", "com": "American Crow", "n": 9},
            {"sci": "Passer domesticus", "com": "House Sparrow", "n": 4},
        ]
        forbidden = mock.Mock(
            side_effect=AssertionError("station mode used a fallback")
        )
        with (
            mock.patch.object(
                self.birdweather, "top_species_for_station", return_value=rows
            ),
            mock.patch.object(self.birdweather, "geocode", forbidden),
            mock.patch.object(self.birdweather, "triangulate", forbidden),
            mock.patch.object(self.birdweather, "ebird_nearby", forbidden),
        ):
            result = self.birdweather.species_for_station("314", target=1, apt_js=apt)
        self.assertEqual(result, [rows[1]])
        forbidden.assert_not_called()

    def test_station_coverage_splits_drawable_and_missing(self):
        apt = self.dims_fixture(("passer-domesticus",))
        rows = [
            {"sci": "Passer domesticus", "com": "House Sparrow", "n": 5},
            {"sci": "Corvus brachyrhynchos", "com": "American Crow", "n": 4},
        ]
        with mock.patch.object(
            self.birdweather, "top_species_for_station", return_value=rows
        ):
            have, missing = self.birdweather.coverage_for_station("314", apt_js=apt)
        self.assertEqual(have, [rows[0]])
        self.assertEqual(missing, [rows[1]])

    def test_zip_midnight_excludes_yesterday_and_never_uses_fallbacks(self):
        today = datetime(2026, 12, 22, 15)

        def timestamp(local):
            return datetime.fromtimestamp(local.timestamp(), UTC).isoformat()

        def detection(local, sci, com):
            return {
                "timestamp": timestamp(local),
                "species": {"scientificName": sci, "commonName": com},
            }

        payload = {
            "data": {
                "detections": {
                    "nodes": [
                        detection(
                            datetime(2026, 12, 21, 23, 59),
                            "Corvus brachyrhynchos",
                            "American Crow",
                        ),
                        detection(
                            datetime(2026, 12, 22, 0),
                            "Passer domesticus",
                            "House Sparrow",
                        ),
                        detection(
                            datetime(2026, 12, 22, 10),
                            "Passer domesticus",
                            "House Sparrow",
                        ),
                        detection(
                            datetime(2026, 12, 22, 11), "Missing bird", "Missing"
                        ),
                    ],
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                }
            }
        }
        forbidden = mock.Mock(
            side_effect=AssertionError("midnight mode used older fallback")
        )
        with (
            mock.patch.object(self.birdweather, "geocode", return_value=(1, 2)),
            mock.patch.object(self.birdweather, "_graphql", return_value=payload),
            mock.patch.object(self.birdweather, "triangulate", forbidden),
            mock.patch.object(self.birdweather, "ebird_nearby", forbidden),
        ):
            rows = self.birdweather.species_for_zip_since_midnight(
                "94107",
                radii=(15,),
                drawable={"passer-domesticus", "corvus-brachyrhynchos"},
                today=today,
            )
        self.assertEqual(
            rows, [{"sci": "Passer domesticus", "com": "House Sparrow", "n": 2}]
        )
        forbidden.assert_not_called()

    def test_zip_midnight_empty_today_is_success_but_bad_detection_data_fails(self):
        today = datetime(2026, 12, 22, 15)
        prior = datetime.fromtimestamp(
            datetime(2026, 12, 21, 12).timestamp(), UTC
        ).isoformat()
        yesterday = {
            "data": {
                "detections": {
                    "nodes": [
                        {
                            "timestamp": prior,
                            "species": {"scientificName": "Passer domesticus"},
                        },
                    ],
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                }
            }
        }
        with mock.patch.object(self.birdweather, "_graphql", return_value=yesterday):
            self.assertEqual(self.birdweather._today_counts(1, 2, 15, today, 20), [])
        for payload in (
            {"data": {}},
            {"data": {"detections": None}},
            {"data": {"detections": {"nodes": []}}},
            {
                "data": {
                    "detections": {"nodes": [None], "pageInfo": {"hasNextPage": False}}
                }
            },
        ):
            with (
                self.subTest(payload=payload),
                mock.patch.object(self.birdweather, "_graphql", return_value=payload),
                self.assertRaises(self.birdweather.BirdWeatherError),
            ):
                self.birdweather._today_counts(1, 2, 15, today, 20)
        with (
            mock.patch.object(
                self.birdweather,
                "_graphql",
                side_effect=self.birdweather.BirdWeatherError("offline"),
            ),
            self.assertRaises(self.birdweather.BirdWeatherError),
        ):
            self.birdweather._today_counts(1, 2, 15, today, 20)

    def test_zip_midnight_expands_radius_and_keeps_sampled_date(self):
        counts = [[], [{"sci": "Passer domesticus", "com": "House Sparrow", "n": 2}]]
        today = datetime(2026, 12, 22, 15)
        with (
            mock.patch.object(self.birdweather, "geocode", return_value=(1, 2)),
            mock.patch.object(
                self.birdweather, "_today_counts", side_effect=counts
            ) as detections,
        ):
            rows = self.birdweather.species_for_zip_since_midnight(
                "94107", radii=(15, 30), drawable={"passer-domesticus"}, today=today
            )
        self.assertEqual(rows, counts[1])
        self.assertEqual([call.args[2] for call in detections.call_args_list], [15, 30])
        self.assertEqual(
            [call.args[3] for call in detections.call_args_list], [today, today]
        )

    def test_zip_midnight_returns_every_drawable_species_in_selected_radius(self):
        rows = [
            {"sci": f"Bird {i}", "com": f"Bird {i}", "n": 20 - i} for i in range(11)
        ]
        with (
            mock.patch.object(self.birdweather, "geocode", return_value=(1, 2)),
            mock.patch.object(self.birdweather, "_today_counts", return_value=rows),
        ):
            actual = self.birdweather.species_for_zip_since_midnight(
                "94107",
                radii=(15,),
                drawable={self.birdweather.slugify(row["sci"]) for row in rows},
                today=datetime(2026, 12, 22, 15),
            )
        self.assertEqual(actual, rows)

    def test_zip_midnight_finds_saved_bird_before_reusing_search_radius(self):
        nearby = [
            {"sci": f"Local bird {i}", "com": f"Local bird {i}", "n": 1}
            for i in range(10)
        ]
        owl = {"sci": "Megascops asio", "com": "Eastern Screech-Owl", "n": 100}
        radius_info = {}
        with (
            mock.patch.object(self.birdweather, "geocode", return_value=(1, 2)),
            mock.patch.object(
                self.birdweather, "_today_counts", side_effect=[nearby, nearby + [owl]]
            ) as counts,
        ):
            rows = self.birdweather.species_for_zip_since_midnight(
                "94107",
                radii=(15, 30, 50),
                drawable={
                    self.birdweather.slugify(row["sci"]) for row in nearby + [owl]
                },
                required_slugs={"megascops-asio"},
                radius_info=radius_info,
                today=datetime(2026, 12, 22, 15),
            )
        self.assertEqual([call.args[2] for call in counts.call_args_list], [15, 30])
        self.assertEqual(radius_info["miles"], 30)
        self.assertIn(owl, rows)

    def test_zip_midnight_paginates_detections_and_rejects_stuck_cursor(self):
        pages = [
            {
                "data": {
                    "detections": {
                        "nodes": [],
                        "pageInfo": {"hasNextPage": True, "endCursor": "next"},
                    }
                }
            },
            {
                "data": {
                    "detections": {
                        "nodes": [],
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                    }
                }
            },
        ]
        with mock.patch.object(
            self.birdweather, "_graphql", side_effect=pages
        ) as graphql:
            self.assertEqual(
                self.birdweather._today_counts(
                    1, 2, 15, datetime(2026, 12, 22, 15), 20
                ),
                [],
            )
        self.assertIsNone(graphql.call_args_list[0].kwargs["variables"]["after"])
        self.assertEqual(graphql.call_args_list[1].kwargs["variables"]["after"], "next")
        stuck = {
            "data": {
                "detections": {
                    "nodes": [],
                    "pageInfo": {"hasNextPage": True, "endCursor": "next"},
                }
            }
        }
        with (
            mock.patch.object(self.birdweather, "_graphql", return_value=stuck),
            self.assertRaises(self.birdweather.BirdWeatherError),
        ):
            self.birdweather._today_counts(1, 2, 15, datetime(2026, 12, 22, 15), 20)

    def test_strict_transport_rejects_errors_and_oversized_bodies(self):
        class Response:
            def __init__(self, body):
                self.body = body

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _limit):
                return self.body

        for body in (b'{"errors":[{"message":"no"}]}', b"x" * 2_000_001):
            with (
                self.subTest(size=len(body)),
                mock.patch.object(
                    self.birdweather.urllib.request,
                    "urlopen",
                    return_value=Response(body),
                ),
                self.assertRaises(self.birdweather.BirdWeatherError),
            ):
                self.birdweather._graphql(
                    "query Test { station(id: 1) { id } }", 1, strict=True
                )


class FrameDisplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.birdweather = load_module("birdweather", FRAME / "birdweather.py")
        modules = {"birdweather": cls.birdweather}
        if importlib.util.find_spec("fcntl") is None:
            modules["fcntl"] = types.ModuleType("fcntl")
        if importlib.util.find_spec("PIL") is None:
            pil = types.ModuleType("PIL")
            for part in ("Image", "ImageChops", "ImageDraw"):
                setattr(pil, part, types.ModuleType(f"PIL.{part}"))
            modules["PIL"] = pil
        module_patch = mock.patch.dict(sys.modules, modules)
        module_patch.start()
        cls.addClassCleanup(module_patch.stop)
        cls.display = load_module("frame_display_test", FRAME / "display.py")

    def config(self, **updates):
        cfg = dict(self.display.DEFAULTS)
        cfg.update(species_source="birdweather", **updates)
        return cfg

    def test_display_routes_station_and_preserves_zip_mode(self):
        with (
            mock.patch.object(
                self.birdweather, "species_for_station", return_value=[]
            ) as station,
            mock.patch.object(
                self.birdweather, "species_for_zip", return_value=[]
            ) as zip_mode,
        ):
            self.assertEqual(
                self.display.fetch_species(self.config(bw_station_id="314")), []
            )
            station.assert_called_once_with("314", days=7)
            zip_mode.assert_not_called()

        with (
            mock.patch.object(
                self.birdweather, "species_for_station", return_value=[]
            ) as station,
            mock.patch.object(
                self.birdweather, "species_for_zip", return_value=[]
            ) as zip_mode,
        ):
            self.assertEqual(self.display.fetch_species(self.config(zip="94107")), [])
            zip_mode.assert_called_once_with("94107", country="us", days=7)
            station.assert_not_called()

        with (
            mock.patch.object(
                self.birdweather, "species_for_zip_since_midnight", return_value=[]
            ) as midnight,
            mock.patch.object(self.birdweather, "species_for_zip") as rolling,
        ):
            now = datetime(2026, 12, 22, 15)
            cfg = self.config(zip="94107", bw_since_midnight=True, _bw_now=now)
            self.assertEqual(self.display.fetch_species(cfg), [])
            midnight.assert_called_once_with("94107", country="us", today=now)
            rolling.assert_not_called()

    def test_midnight_scope_changes_with_date_even_when_list_is_empty(self):
        cfg = self.config(zip="94107", bw_since_midnight=True)
        yesterday = self.display.signature(
            [],
            self.display.birdweather_signature_scope(
                {**cfg, "_bw_now": datetime(2026, 12, 21, 15)}
            ),
        )
        today = self.display.signature(
            [],
            self.display.birdweather_signature_scope(
                {**cfg, "_bw_now": datetime(2026, 12, 22, 15)}
            ),
        )
        self.assertNotEqual(yesterday, today)

    def test_fifo_selection_admits_once_per_hour_and_rotates_oldest(self):
        birds = [
            {"sci": f"Bird {index}", "com": f"Bird {index}", "n": 30 - index}
            for index in range(14)
        ]
        state = {}
        scope = "today"
        for hour in range(1, 13):
            rows, displayed = self.display.select_fifo_species(
                birds, state, scope, hour, 1, 12
            )
            self.assertEqual(
                [row["sci"] for row in rows], [f"Bird {index}" for index in range(hour)]
            )
            state = {"displayed_species": displayed}
            reordered = list(reversed(birds))
            rows, same_hour = self.display.select_fifo_species(
                reordered, state, scope, hour, 1, 12
            )
            self.assertEqual(
                [row["sci"] for row in rows], [f"Bird {index}" for index in range(hour)]
            )
            self.assertEqual(same_hour, displayed)

        rows, displayed = self.display.select_fifo_species(
            birds, state, scope, 13, 1, 12
        )
        self.assertEqual(
            [row["sci"] for row in rows], [f"Bird {index}" for index in range(1, 13)]
        )
        state = {"displayed_species": displayed}
        rows, displayed = self.display.select_fifo_species(
            birds, state, scope, 14, 1, 12
        )
        self.assertEqual(
            [row["sci"] for row in rows], [f"Bird {index}" for index in range(2, 14)]
        )
        state = {"displayed_species": displayed}
        rows, unchanged = self.display.select_fifo_species(
            birds[2:14], state, scope, 15, 1, 12
        )
        self.assertEqual(
            [row["sci"] for row in rows], [f"Bird {index}" for index in range(2, 14)]
        )
        self.assertEqual(unchanged["slugs"], displayed["slugs"])
        rows, next_day = self.display.select_fifo_species(
            birds, state, "tomorrow", 1, 1, 12
        )
        self.assertEqual([row["sci"] for row in rows], ["Bird 0"])
        self.assertEqual(next_day["seen"], ["bird-0"])

    def test_fifo_starts_fresh_when_old_selection_has_no_rotation_state(self):
        birds = [
            {"sci": f"Bird {index}", "com": f"Bird {index}", "n": 30 - index}
            for index in range(25)
        ]
        old_state = {
            "displayed_species": {
                "scope": "today",
                "slugs": [f"bird-{index}" for index in range(25)],
            }
        }
        rows, displayed = self.display.select_fifo_species(
            birds, old_state, "today", 1, 1, 12
        )
        self.assertEqual([row["sci"] for row in rows], ["Bird 0"])
        self.assertEqual(displayed["slugs"], ["bird-0"])

    def test_fifo_preview_and_failed_push_do_not_use_hour(self):
        birds = [
            {"sci": name, "com": name, "n": 3 - index}
            for index, name in enumerate(("Bird A", "Bird B", "Bird C"))
        ]
        with tempfile.TemporaryDirectory() as directory:
            state_path = pathlib.Path(directory) / "state.json"
            cfg = self.config(
                zip="94107",
                bw_since_midnight=True,
                fifo_rotation=True,
                daily_start_hour=1,
                max_birds_displayed=2,
                state=str(state_path),
            )
            bundle_runtime = types.ModuleType("bundle_runtime")
            bundle_runtime.active_bundle = lambda _root: None
            rendered = []

            def obtain(_cfg, species, _bundle, *, capture=None):
                rendered.append([row["sci"] for row in species])
                capture["species"] = species
                return object()

            with (
                mock.patch.dict(sys.modules, {"bundle_runtime": bundle_runtime}),
                mock.patch.object(
                    self.display, "fetch_species", return_value=birds
                ) as fetch,
                mock.patch.object(self.display, "obtain_image", side_effect=obtain),
                mock.patch.object(
                    self.display, "fit_panel", side_effect=lambda image: image
                ),
                mock.patch.object(
                    self.display, "mat_and_center", side_effect=lambda image, *_: image
                ),
                mock.patch.object(
                    self.display, "zoom_panel", side_effect=lambda image, *_: image
                ),
                mock.patch.object(
                    self.display, "quantize_spectra6", return_value=mock.Mock()
                ),
                mock.patch.object(
                    self.display,
                    "push_panel",
                    side_effect=[None, None, RuntimeError("panel"), None, None, None],
                ) as push,
                mock.patch.object(
                    self.display.time,
                    "time",
                    side_effect=[
                        datetime(2026, 12, 22, 0, 30).timestamp(),
                        datetime(2026, 12, 22, 1).timestamp(),
                        datetime(2026, 12, 22, 1, 20).timestamp(),
                        datetime(2026, 12, 22, 1, 30).timestamp(),
                        datetime(2026, 12, 22, 2).timestamp(),
                        datetime(2026, 12, 22, 2, 20).timestamp(),
                        datetime(2026, 12, 22, 2, 40).timestamp(),
                        datetime(2026, 12, 22, 3).timestamp(),
                    ],
                ),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertTrue(self.display.run(cfg, force=True))
                fetch.assert_not_called()
                self.assertFalse(state_path.exists())
                self.assertTrue(self.display.run(cfg, force=True))
                self.assertTrue(self.display.run(cfg, force=True))
                self.assertTrue(
                    self.display.run(
                        cfg,
                        force=True,
                        preview=str(pathlib.Path(directory) / "preview.png"),
                    )
                )
                self.assertFalse(self.display.run(cfg, force=True))
                self.assertTrue(self.display.run(cfg, force=True))
                self.assertTrue(self.display.run(cfg, force=True))
                self.assertTrue(self.display.run(cfg, force=True))
            self.assertEqual(
                rendered,
                [
                    ["Bird A"],
                    ["Bird A"],
                    ["Bird A"],
                    ["Bird A", "Bird B"],
                    ["Bird A", "Bird B"],
                    ["Bird A", "Bird B"],
                    ["Bird B", "Bird C"],
                ],
            )
            self.assertEqual(push.call_count, 6)
            saved = self.display.load_state(str(state_path))["displayed_species"]
            self.assertEqual(saved["slugs"], ["bird-b", "bird-c"])
            self.assertEqual(saved["last_added_hour"], 3)

    def test_fifo_settings_validation(self):
        for key, value in (
            ("fifo_rotation", 1),
            ("daily_start_hour", True),
            ("daily_start_hour", -1),
            ("daily_start_hour", 24),
        ):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                self.display.fifo_settings(self.config(**{key: value}))
        with self.assertRaises(ValueError):
            self.display.fifo_settings(self.config(fifo_rotation=True))

    def test_midnight_frame_keeps_earlier_species_and_resets_next_day(self):
        import contextlib

        owl = {"sci": "Megascops asio", "com": "Eastern Screech-Owl", "n": 1}
        sparrow = {"sci": "Passer domesticus", "com": "House Sparrow", "n": 12}
        bundle = types.SimpleNamespace(
            drawable_slugs=frozenset({"megascops-asio", "passer-domesticus"}),
            reference={"revision": "a" * 64},
        )
        rendered = []

        def obtain(_cfg, species, _bundle, *, capture=None):
            rendered.append([row["sci"] for row in species])
            capture["species"] = species
            return object()

        with tempfile.TemporaryDirectory() as directory:
            cfg = self.config(
                zip="94107",
                bw_since_midnight=True,
                max_birds_added_per_render=0,
                state=str(pathlib.Path(directory) / "state.json"),
            )
            bundle_runtime = types.ModuleType("bundle_runtime")
            bundle_runtime.active_bundle = lambda _root: bundle
            with (
                mock.patch.dict(sys.modules, {"bundle_runtime": bundle_runtime}),
                mock.patch.object(
                    self.display,
                    "fetch_species",
                    side_effect=[[owl], [sparrow], [], []],
                ),
                mock.patch.object(self.display, "obtain_image", side_effect=obtain),
                mock.patch.object(
                    self.display, "fit_panel", side_effect=lambda image: image
                ),
                mock.patch.object(
                    self.display,
                    "mat_and_center",
                    side_effect=lambda image, *_args: image,
                ),
                mock.patch.object(
                    self.display, "zoom_panel", side_effect=lambda image, *_args: image
                ),
                mock.patch.object(self.display, "push_panel"),
                mock.patch.object(
                    self.display.time,
                    "time",
                    side_effect=[
                        datetime(2026, 12, 22, 0, 30).timestamp(),
                        datetime(2026, 12, 22, 8).timestamp(),
                        datetime(2026, 12, 22, 9).timestamp(),
                        datetime(2026, 12, 23, 8).timestamp(),
                    ],
                ),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertTrue(self.display.run(cfg, force=True))
                self.assertTrue(self.display.run(cfg, force=True, use_signature=False))
                self.assertTrue(self.display.run(cfg, force=True))
                self.assertTrue(self.display.run(cfg, force=True))
            self.assertEqual(
                rendered,
                [
                    ["Megascops asio"],
                    ["Passer domesticus", "Megascops asio"],
                    ["Passer domesticus", "Megascops asio"],
                    [],
                ],
            )

    def test_midnight_display_limit_keeps_hidden_birds_for_later(self):
        import contextlib

        sparrow = {"sci": "Passer domesticus", "com": "House Sparrow", "n": 12}
        robin = {"sci": "Turdus migratorius", "com": "American Robin", "n": 8}
        owl = {"sci": "Megascops asio", "com": "Eastern Screech-Owl", "n": 1}
        gull = {"sci": "Larus argentatus", "com": "Herring Gull", "n": 2}
        bundle = types.SimpleNamespace(
            drawable_slugs=frozenset(
                {
                    "passer-domesticus",
                    "turdus-migratorius",
                    "megascops-asio",
                    "larus-argentatus",
                }
            ),
            reference={"revision": "a" * 64},
        )
        rendered = []

        def obtain(_cfg, species, _bundle, *, capture=None):
            rendered.append([row["sci"] for row in species])
            capture["species"] = species
            return object()

        with tempfile.TemporaryDirectory() as directory:
            state_path = pathlib.Path(directory) / "state.json"
            cfg = self.config(
                zip="94107",
                bw_since_midnight=True,
                max_birds_displayed=2,
                max_birds_added_per_render=10,
                state=str(state_path),
            )
            bundle_runtime = types.ModuleType("bundle_runtime")
            bundle_runtime.active_bundle = lambda _root: bundle
            with (
                mock.patch.dict(sys.modules, {"bundle_runtime": bundle_runtime}),
                mock.patch.object(
                    self.display,
                    "fetch_species",
                    side_effect=[
                        [robin, sparrow],
                        [sparrow, robin, owl],
                        [sparrow, robin, owl, gull],
                        [sparrow, robin],
                        [sparrow, robin],
                        [],
                    ],
                ),
                mock.patch.object(self.display, "obtain_image", side_effect=obtain),
                mock.patch.object(
                    self.display, "fit_panel", side_effect=lambda image: image
                ),
                mock.patch.object(
                    self.display,
                    "mat_and_center",
                    side_effect=lambda image, *_args: image,
                ),
                mock.patch.object(
                    self.display, "zoom_panel", side_effect=lambda image, *_args: image
                ),
                mock.patch.object(self.display, "push_panel") as push,
                mock.patch.object(
                    self.display.time,
                    "time",
                    side_effect=[
                        datetime(2026, 12, 22, 0, 30).timestamp(),
                        datetime(2026, 12, 22, 1).timestamp(),
                        datetime(2026, 12, 22, 2).timestamp(),
                        datetime(2026, 12, 22, 3).timestamp(),
                        datetime(2026, 12, 22, 4).timestamp(),
                        datetime(2026, 12, 23, 1).timestamp(),
                    ],
                ),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertTrue(self.display.run(cfg))
                first = self.display.load_state(str(state_path))
                self.assertTrue(self.display.run(cfg))
                skipped = self.display.load_state(str(state_path))
                self.assertEqual(push.call_count, 1)
                self.assertEqual(skipped["signature"], first["signature"])
                self.assertEqual(skipped["last_refresh"], first["last_refresh"])
                self.assertEqual(len(skipped["midnight_species"]["species"]), 3)

                with mock.patch.object(
                    self.display, "in_quiet_hours", return_value=True
                ):
                    self.assertTrue(self.display.run(cfg))
                quiet = self.display.load_state(str(state_path))
                self.assertEqual(push.call_count, 1)
                self.assertEqual(quiet["signature"], first["signature"])
                self.assertEqual(quiet["last_refresh"], first["last_refresh"])
                self.assertEqual(len(quiet["midnight_species"]["species"]), 4)

                cfg["max_birds_displayed"] = 0
                self.assertTrue(self.display.run(cfg))
                cfg["max_birds_displayed"] = 1
                self.assertTrue(self.display.run(cfg, force=True, use_signature=False))
                cfg["max_birds_displayed"] = 0
                self.assertTrue(self.display.run(cfg))

            self.assertEqual(
                rendered,
                [
                    ["Passer domesticus", "Turdus migratorius"],
                    [
                        "Passer domesticus",
                        "Turdus migratorius",
                        "Larus argentatus",
                        "Megascops asio",
                    ],
                    [
                        "Passer domesticus",
                        "Turdus migratorius",
                        "Larus argentatus",
                        "Megascops asio",
                    ],
                    [],
                ],
            )
            self.assertEqual(push.call_count, 4)
            self.assertEqual(
                self.display.load_state(str(state_path))["midnight_species"]["species"],
                [],
            )

    def test_midnight_top_bird_refreshes_counts_at_previous_radius(self):
        locals_ = [
            {"sci": f"Local bird {i}", "com": f"Local bird {i}", "n": 10}
            for i in range(10)
        ]
        owl = {"sci": "Megascops asio", "com": "Eastern Screech-Owl", "n": 1}
        heard_later = {**owl, "n": 100}
        first_local = locals_[:9]
        first_wide = first_local + [owl]
        second_wide = locals_ + [heard_later]
        bundle = types.SimpleNamespace(
            drawable_slugs=frozenset(
                self.birdweather.slugify(row["sci"]) for row in second_wide
            ),
            reference={"revision": "a" * 64},
        )
        searched = []
        rendered = []

        def counts(_lat, _lon, miles, _today, _timeout):
            searched.append(miles)
            return [first_local, first_wide, second_wide][len(searched) - 1]

        def obtain(_cfg, species, _bundle, *, capture=None):
            rendered.append([row["sci"] for row in species])
            capture["species"] = species
            return object()

        with tempfile.TemporaryDirectory() as directory:
            state_path = pathlib.Path(directory) / "state.json"
            cfg = self.config(
                zip="94107",
                bw_since_midnight=True,
                max_birds_displayed=0,
                state=str(state_path),
            )
            bundle_runtime = types.ModuleType("bundle_runtime")
            bundle_runtime.active_bundle = lambda _root: bundle
            with (
                mock.patch.dict(sys.modules, {"bundle_runtime": bundle_runtime}),
                mock.patch.object(self.birdweather, "geocode", return_value=(1, 2)),
                mock.patch.object(
                    self.birdweather, "_today_counts", side_effect=counts
                ),
                mock.patch.object(self.display, "obtain_image", side_effect=obtain),
                mock.patch.object(
                    self.display, "fit_panel", side_effect=lambda image: image
                ),
                mock.patch.object(
                    self.display,
                    "mat_and_center",
                    side_effect=lambda image, *_args: image,
                ),
                mock.patch.object(
                    self.display, "zoom_panel", side_effect=lambda image, *_args: image
                ),
                mock.patch.object(self.display, "push_panel"),
                mock.patch.object(
                    self.display.time,
                    "time",
                    side_effect=[
                        datetime(2026, 12, 22, 1).timestamp(),
                        datetime(2026, 12, 22, 8).timestamp(),
                    ],
                ),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertTrue(self.display.run(cfg, force=True))
                self.assertTrue(self.display.run(cfg, force=True))

            self.assertEqual(searched, [15, 30, 30])
            self.assertEqual(
                rendered, [["Local bird 0"], ["Megascops asio", "Local bird 0"]]
            )
            saved = self.display.load_state(str(state_path))["midnight_species"]
            self.assertEqual(saved["radius"], 30)
            self.assertEqual(saved["species"][0]["sci"], "Megascops asio")

    def test_midnight_additions_commit_only_after_panel_success(self):
        birds = [
            {"sci": name, "com": name, "n": count}
            for name, count in (("Bird A", 3), ("Bird B", 2), ("Bird C", 1))
        ]
        b_louder = {**birds[1], "n": 4}
        c_louder = {**birds[2], "n": 5}
        seen = []

        def obtain(_cfg, species, _bundle, *, capture=None):
            seen.append([row["sci"] for row in species])
            capture["species"] = species
            return object()

        with tempfile.TemporaryDirectory() as directory:
            state_path = pathlib.Path(directory) / "state.json"
            cfg = self.config(
                zip="94107", bw_since_midnight=True, state=str(state_path)
            )
            bundle_runtime = types.ModuleType("bundle_runtime")
            bundle_runtime.active_bundle = lambda _root: None
            with (
                mock.patch.dict(sys.modules, {"bundle_runtime": bundle_runtime}),
                mock.patch.object(
                    self.display,
                    "fetch_species",
                    side_effect=[
                        birds,
                        [b_louder, birds[0], birds[2]],
                        [c_louder, b_louder, birds[0]],
                        [c_louder, b_louder, birds[0]],
                        [c_louder, b_louder, birds[0]],
                        [c_louder, b_louder, birds[0]],
                        [c_louder],
                    ],
                ),
                mock.patch.object(self.display, "obtain_image", side_effect=obtain),
                mock.patch.object(
                    self.display, "fit_panel", side_effect=lambda img: img
                ),
                mock.patch.object(
                    self.display, "mat_and_center", side_effect=lambda img, *_: img
                ),
                mock.patch.object(
                    self.display, "zoom_panel", side_effect=lambda img, *_: img
                ),
                mock.patch.object(
                    self.display, "quantize_spectra6", return_value=mock.Mock()
                ),
                mock.patch.object(
                    self.display,
                    "push_panel",
                    side_effect=[None, None, RuntimeError("panel"), None, None],
                ) as push,
                mock.patch.object(
                    self.display,
                    "in_quiet_hours",
                    side_effect=[False, False, False, True, False, False],
                ),
                mock.patch.object(
                    self.display.time,
                    "time",
                    side_effect=[
                        datetime(2026, 12, 22, hour).timestamp()
                        for hour in (1, 2, 3, 4, 5, 6)
                    ]
                    + [datetime(2026, 12, 23, 1).timestamp()],
                ),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertTrue(self.display.run(cfg))
                self.assertEqual(
                    self.display.load_state(str(state_path))["displayed_species"][
                        "slugs"
                    ],
                    ["bird-a"],
                )
                self.assertTrue(self.display.run(cfg))
                self.assertEqual(
                    self.display.load_state(str(state_path))["displayed_species"][
                        "slugs"
                    ],
                    ["bird-b", "bird-a"],
                )
                self.assertTrue(
                    self.display.run(
                        cfg, preview=str(pathlib.Path(directory) / "preview.png")
                    )
                )
                self.assertFalse(self.display.run(cfg))
                self.assertTrue(self.display.run(cfg))
                self.assertEqual(
                    self.display.load_state(str(state_path))["displayed_species"][
                        "slugs"
                    ],
                    ["bird-b", "bird-a"],
                )
                self.assertTrue(self.display.run(cfg))
                self.assertEqual(
                    self.display.load_state(str(state_path))["displayed_species"][
                        "slugs"
                    ],
                    ["bird-c", "bird-b", "bird-a"],
                )
                self.assertTrue(self.display.run(cfg))
                self.assertEqual(
                    self.display.load_state(str(state_path))["displayed_species"][
                        "slugs"
                    ],
                    ["bird-c"],
                )
            self.assertEqual(push.call_count, 5)
            self.assertEqual(
                seen,
                [
                    ["Bird A"],
                    ["Bird B", "Bird A"],
                    ["Bird C", "Bird B", "Bird A"],
                    ["Bird C", "Bird B", "Bird A"],
                    ["Bird C", "Bird B", "Bird A"],
                    ["Bird C"],
                ],
            )

    def test_existing_panel_birds_survive_upgrade_when_signature_matches(self):
        birds = [
            {"sci": name, "com": name, "n": count}
            for name, count in (("Bird A", 3), ("Bird B", 2), ("Bird C", 1))
        ]
        now = datetime(2026, 12, 22, 2)
        rendered = []
        bundle = types.SimpleNamespace(
            drawable_slugs=frozenset({"bird-a", "bird-b", "bird-c"}),
            reference={"revision": "a" * 64},
        )
        bundle_runtime = types.ModuleType("bundle_runtime")
        bundle_runtime.active_bundle = lambda _root: bundle

        def obtain(_cfg, species, _bundle, *, capture=None):
            rendered.append([row["sci"] for row in species])
            capture["species"] = species
            return object()

        with tempfile.TemporaryDirectory() as directory:
            state_path = pathlib.Path(directory) / "state.json"
            cfg = self.config(
                zip="94107",
                bw_since_midnight=True,
                shoot_title="Birds {date}",
                state=str(state_path),
            )
            scope = self.display.birdweather_signature_scope({**cfg, "_bw_now": now})
            signature_scope = scope + "|title-date:December 22, 2026"
            for previous_signature, expected in (
                (
                    self.display.panel_signature(birds[:2], signature_scope, bundle),
                    ["Bird A", "Bird B", "Bird C"],
                ),
                ("different", ["Bird A"]),
            ):
                with self.subTest(previous_signature=previous_signature):
                    state_path.write_text(
                        json.dumps(
                            {
                                "signature": previous_signature,
                                "last_refresh": datetime(2026, 12, 22, 1).timestamp(),
                                "midnight_species": {"scope": scope, "species": birds},
                            }
                        ),
                        encoding="utf-8",
                    )
                    with (
                        mock.patch.dict(
                            sys.modules, {"bundle_runtime": bundle_runtime}
                        ),
                        mock.patch.object(
                            self.display, "fetch_species", return_value=birds
                        ),
                        mock.patch.object(
                            self.display, "obtain_image", side_effect=obtain
                        ),
                        mock.patch.object(
                            self.display, "fit_panel", side_effect=lambda img: img
                        ),
                        mock.patch.object(
                            self.display,
                            "mat_and_center",
                            side_effect=lambda img, *_: img,
                        ),
                        mock.patch.object(
                            self.display, "zoom_panel", side_effect=lambda img, *_: img
                        ),
                        mock.patch.object(self.display, "push_panel"),
                        mock.patch.object(
                            self.display.time, "time", return_value=now.timestamp()
                        ),
                        contextlib.redirect_stdout(io.StringIO()),
                    ):
                        self.assertTrue(self.display.run(cfg))
                    self.assertEqual(rendered.pop(), expected)

    def test_midnight_radius_resets_with_scope_and_handles_old_state(self):
        scope = "birdweather:zip:us:94107:today:2026-12-22"
        old_state = {
            "midnight_species": {
                "scope": scope,
                "species": [
                    {"sci": "Megascops asio", "com": "Eastern Screech-Owl", "n": 1}
                ],
            }
        }
        self.assertIsNone(self.display.midnight_minimum_radius(old_state, scope))
        self.assertEqual(
            self.display.midnight_required_slugs(old_state, scope),
            ("megascops-asio",),
        )
        self.assertEqual(
            self.display.midnight_required_slugs(
                {"midnight_species": {"scope": scope, "species": []}}, scope
            ),
            (),
        )
        self.assertIsNone(
            self.display.midnight_minimum_radius(
                old_state, "birdweather:zip:us:94107:today:2026-12-23"
            )
        )
        self.assertIsNone(
            self.display.midnight_minimum_radius(
                old_state, "birdweather:zip:us:21402:today:2026-12-22"
            )
        )
        self.assertIsNone(
            self.display.midnight_minimum_radius(
                old_state, "birdweather:zip:ca:94107:today:2026-12-22"
            )
        )

    def test_display_limit_rejects_non_integer_and_negative_values(self):
        for value in (True, -1, 1.5, "2", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.display.run(
                    self.config(
                        zip="94107",
                        bw_since_midnight=True,
                        max_birds_displayed=value,
                    )
                )

    def test_addition_limit_rejects_non_integer_and_negative_values(self):
        for value in (True, -1, 1.5, "2", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.display.run(
                    self.config(
                        zip="94107",
                        bw_since_midnight=True,
                        max_birds_added_per_render=value,
                    )
                )

    def test_midnight_fetch_survives_render_failure_without_marking_panel_updated(self):
        import contextlib

        owl = {"sci": "Megascops asio", "com": "Eastern Screech-Owl", "n": 1}
        with tempfile.TemporaryDirectory() as directory:
            state_path = pathlib.Path(directory) / "state.json"
            state_path.write_text(
                json.dumps({"signature": "old", "last_refresh": 123}),
                encoding="utf-8",
            )
            cfg = self.config(
                zip="94107",
                bw_since_midnight=True,
                max_birds_displayed=1,
                state=str(state_path),
            )
            bundle_runtime = types.ModuleType("bundle_runtime")
            bundle_runtime.active_bundle = lambda _root: None
            with (
                mock.patch.dict(sys.modules, {"bundle_runtime": bundle_runtime}),
                mock.patch.object(self.display, "fetch_species", return_value=[owl]),
                mock.patch.object(
                    self.display,
                    "obtain_image",
                    side_effect=RuntimeError("render failed"),
                ),
                mock.patch.object(self.display, "push_panel") as push,
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertFalse(self.display.run(cfg, force=True))
            push.assert_not_called()
            saved = self.display.load_state(str(state_path))
            self.assertEqual(saved["signature"], "old")
            self.assertEqual(saved["last_refresh"], 123)
            self.assertEqual(saved["midnight_species"]["species"], [owl])

    def test_midnight_retention_respects_zip_country_and_active_bundle(self):
        owl = {"sci": "Megascops asio", "com": "Eastern Screech-Owl", "n": 1}
        cfg = self.config(
            zip="94107",
            bw_country="us",
            bw_since_midnight=True,
            _bw_now=datetime(2026, 12, 22, 8),
        )
        scope = self.display.birdweather_signature_scope(cfg)
        state = {"midnight_species": {"scope": scope, "species": [owl]}}

        self.assertEqual(
            self.display.retain_midnight_species([], state, scope, {"megascops-asio"}),
            [owl],
        )
        for changed in ({"zip": "94108"}, {"bw_country": "ca"}):
            with self.subTest(changed=changed):
                other_scope = self.display.birdweather_signature_scope(
                    {**cfg, **changed}
                )
                self.assertEqual(
                    self.display.retain_midnight_species([], state, other_scope), []
                )
        self.assertEqual(
            self.display.retain_midnight_species([], state, scope, set()), []
        )
        with mock.patch.object(
            self.birdweather,
            "drawable_slugs",
            return_value={"passer-domesticus"},
        ):
            self.assertEqual(self.display.retain_midnight_species([], state, scope), [])

    def test_midnight_fetch_failure_leaves_previous_frame_in_place(self):
        import contextlib

        with tempfile.TemporaryDirectory() as directory:
            state_path = pathlib.Path(directory) / "state.json"
            initial = {"signature": "old", "last_refresh": 1}
            state_path.write_text(json.dumps(initial), encoding="utf-8")
            cfg = self.config(
                zip="94107", bw_since_midnight=True, state=str(state_path)
            )
            bundle_runtime = types.ModuleType("bundle_runtime")
            bundle_runtime.active_bundle = lambda _root: None
            with (
                mock.patch.dict(sys.modules, {"bundle_runtime": bundle_runtime}),
                mock.patch.object(
                    self.display,
                    "fetch_species",
                    side_effect=RuntimeError("BirdWeather offline"),
                ),
                mock.patch.object(self.display, "obtain_image") as render,
                mock.patch.object(self.display, "push_panel") as push,
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertFalse(self.display.run(cfg, force=True))
            render.assert_not_called()
            push.assert_not_called()
            self.assertEqual(
                json.loads(state_path.read_text(encoding="utf-8")), initial
            )

    def test_display_rejects_ambiguous_or_missing_birdweather_locator(self):
        for cfg in (self.config(), self.config(zip="94107", bw_station_id="314")):
            with self.subTest(cfg=cfg), self.assertRaises(ValueError):
                self.display.fetch_species(cfg)

    def test_station_identity_is_part_of_change_signature(self):
        species = [{"sci": "Passer domesticus", "n": 5}]
        first = self.display.signature(
            species,
            self.display.birdweather_signature_scope(self.config(bw_station_id="314")),
        )
        second = self.display.signature(
            species,
            self.display.birdweather_signature_scope(self.config(bw_station_id="315")),
        )
        self.assertNotEqual(first, second)

    def test_unscoped_signature_stays_compatible_with_existing_frames(self):
        species = [{"sci": "Passer domesticus", "n": 5}]
        items = [("passer-domesticus", self.display._bucket(5))]
        expected = hashlib.sha256(json.dumps(items).encode()).hexdigest()[:16]
        self.assertEqual(self.display.signature(species), expected)


class FrameShootTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        playwright = types.ModuleType("playwright")
        sync_api = types.ModuleType("playwright.sync_api")
        sync_api.TimeoutError = RuntimeError
        sync_api.sync_playwright = lambda: None
        sys.modules.setdefault("playwright", playwright)
        sys.modules.setdefault("playwright.sync_api", sync_api)
        cls.shoot = load_module("frame_shoot_test", FRAME / "shoot.py")

    def test_birdweather_title_defaults_do_not_override_empty_strings(self):
        calls = []
        with (
            mock.patch.object(
                self.shoot, "_serve_frontend", return_value=(object(), 1234)
            ),
            mock.patch.object(
                self.shoot,
                "shoot",
                side_effect=lambda *args, **kwargs: calls.append(kwargs),
            ),
        ):
            self.shoot.shoot_birdweather("out.png", [], title="", subtitle="")
            self.shoot.shoot_birdweather("out.png", [], title=None, subtitle=None)
        self.assertEqual((calls[0]["title"], calls[0]["subtitle"]), ("", ""))
        self.assertEqual(
            (calls[1]["title"], calls[1]["subtitle"]), ("Avian Visitors", "Heard Today")
        )


class FrameGeneratorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.birdweather = sys.modules.get("birdweather") or load_module(
            "birdweather", FRAME / "birdweather.py"
        )
        module_patch = mock.patch.dict(sys.modules, {"birdweather": cls.birdweather})
        module_patch.start()
        cls.addClassCleanup(module_patch.stop)
        cls.generator = load_module(
            "frame_generator_test", FRAME / "generate_illustrations.py"
        )

    def test_generator_routes_station_and_preserves_zip_mode(self):
        with (
            mock.patch.object(
                self.birdweather, "coverage_for_station", return_value=([{}], [])
            ) as station,
            mock.patch.object(
                sys, "argv", ["generate_illustrations.py", "--station-id", "314"]
            ),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(self.generator.main(), 0)
            station.assert_called_once_with("314", 15)

        with (
            mock.patch.object(
                self.birdweather, "coverage_for_zip", return_value=([{}], [])
            ) as zip_mode,
            mock.patch.object(
                sys, "argv", ["generate_illustrations.py", "--zip", "94107"]
            ),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(self.generator.main(), 0)
            zip_mode.assert_called_once_with("94107", "us", 15)

    def test_generator_requires_exactly_one_locator(self):
        for args in ([], ["--zip", "94107", "--station-id", "314"]):
            with (
                self.subTest(args=args),
                mock.patch.object(sys, "argv", ["generate_illustrations.py", *args]),
                contextlib.redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as raised,
            ):
                self.generator.main()
            self.assertEqual(raised.exception.code, 2)


class FrameConfigContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.contract = load_module(
            "frame_config_contract_test",
            FRAME / "config_contract.py",
        )

    def verify(self, text, mode, station=None, zip_code=None, image_url=None):
        with tempfile.TemporaryDirectory() as directory:
            config = pathlib.Path(directory) / "config.toml"
            config.write_text(text, encoding="utf-8")
            return self.contract.verify(
                config,
                mode,
                station,
                zip_code,
                image_url,
            )

    def test_exact_station_contract_accepts_only_the_requested_station(self):
        station = (
            "# birdframe-mode: birdweather\n"
            'species_source = "birdweather"\n'
            'bw_station_id = "314"\n'
            'shoot_title = ""\n'
        )
        self.assertTrue(self.verify(station, "birdweather", station="314"))
        self.assertFalse(self.verify(station, "birdweather", station="313"))
        self.assertFalse(
            self.verify(
                station + 'zip = "94107"\n',
                "birdweather",
                station="314",
            )
        )

    def test_zip_image_and_preserved_local_contracts_remain_supported(self):
        zip_config = (
            "# birdframe-mode: birdweather\n"
            'species_source = "birdweather"\n'
            'zip = "SW1A 1AA"\n'
            'bw_country = "gb"\n'
        )
        self.assertTrue(
            self.verify(
                zip_config,
                "birdweather",
                zip_code="SW1A 1AA",
            )
        )
        self.assertFalse(
            self.verify(
                zip_config,
                "birdweather",
                zip_code="94107",
            )
        )

        image = (
            "# birdframe-mode: image\n"
            'image_url = "https://bird.example/frame.png"\n'
            "shoot = false\n"
        )
        self.assertTrue(
            self.verify(
                image,
                "image",
                image_url="https://bird.example/frame.png",
            )
        )
        self.assertFalse(
            self.verify(
                image,
                "image",
                image_url="https://bird.example/other.png",
            )
        )

        local = 'base_url = "https://birds.example.test"\nshoot = true\n'
        preserved_image = 'image = "~/.birdframe/frame.png"\nshoot = false\n'
        self.assertTrue(self.verify(local, "local"))
        self.assertTrue(self.verify(preserved_image, "local"))
        for bad_url in (
            "http://",
            "https://?x=1",
            "http:// bad host",
            "https://[broken",
        ):
            with self.subTest(bad_url=bad_url):
                self.assertFalse(
                    self.verify(
                        f'base_url = "{bad_url}"\nshoot = true\n',
                        "local",
                    )
                )

    def test_malformed_or_ambiguous_sources_fail_closed(self):
        malformed_station = (
            '# birdframe-mode: birdweather\nbw_station_id = "314"\n',
            (
                "# birdframe-mode: birdweather\n"
                'species_source = "birdweather"\n'
                "[wrong]\n"
                'bw_station_id = "314"\n'
            ),
            (
                "# birdframe-mode: birdweather\n"
                'species_source = "birdweather"\n'
                'bw_station_id = "314\n'
            ),
            (
                "# birdframe-mode: birdweather\n"
                'species_source = "birdweather"\n'
                'bw_station_id = "313"\n'
                'bw_station_id = "314"\n'
            ),
            (
                "# birdframe-mode: birdweather\n"
                'notes = """\n'
                'species_source = "birdweather"\n'
                'bw_station_id = "314"\n'
                '"""\n'
            ),
            (
                "# birdframe-mode: birdweather\n"
                'species_source = "birdweather"\n'
                'bw_station_id = "314"\n'
                '"zip" = "94107"\n'
            ),
            (
                "# birdframe-mode: birdweather\n"
                'species_source = "birdweather"\n'
                'bw_station_id = "314"\n'
                'bw_station_id.extra = "x"\n'
            ),
        )
        for config in malformed_station:
            with self.subTest(config=config):
                self.assertFalse(
                    self.verify(
                        config,
                        "birdweather",
                        station="314",
                    )
                )

        malformed_zip = (
            '# birdframe-mode: birdweather\nzip = "94107"\nbw_country = "us"\n'
        )
        self.assertFalse(
            self.verify(
                malformed_zip,
                "birdweather",
                zip_code="94107",
            )
        )

        ineffective_image = (
            "# birdframe-mode: image\n"
            'image_url = "https://bird.example/frame.png"\n'
            "shoot = true\n"
        )
        self.assertFalse(
            self.verify(
                ineffective_image,
                "image",
                image_url="https://bird.example/frame.png",
            )
        )

        disguised_image = (
            "# birdframe-mode: image\n"
            'image_url = "https://bird.example/frame.png"\n'
            "shoot = false\n"
            '"species_source" = "birdweather"\n'
            '"bw_station_id" = "314"\n'
        )
        self.assertFalse(
            self.verify(
                disguised_image,
                "image",
                image_url="https://bird.example/frame.png",
            )
        )

        disguised_local = (
            "# birdframe-mode: local\n"
            'base_url = "http://birdnet.local"\n'
            "shoot = true\n"
            'species_source = "birdweather"\n'
            'bw_station_id = "314"\n'
        )
        self.assertFalse(self.verify(disguised_local, "local"))

        malformed_preserved_image = (
            'image_url = { hidden = "source" }\n'
            'image = "/tmp/frame.png"\n'
            "shoot = false\n"
        )
        self.assertFalse(self.verify(malformed_preserved_image, "local"))


class FrameInstallerSourceTests(unittest.TestCase):
    def test_hardened_installer_retains_station_and_timer_contracts(self):
        installer = (FRAME / "install.sh").read_text(encoding="utf-8")
        self.assertTrue(installer.startswith("#!/bin/bash -p\n"))
        self.assertIn("--station-id)", installer)
        self.assertIn("--station-id=*)", installer)
        self.assertIn(
            'SANITIZED_ARGS+=(--station-id "$2")',
            installer,
        )
        self.assertIn(
            'SANITIZED_ARGS+=(--station-id "$STATION_ID")',
            installer,
        )
        self.assertIn('"$FRAME/config_contract.py"', installer)
        self.assertNotIn(
            "\"$FRAME/.venv/bin/python\" -c 'import tomllib'",
            installer,
        )
        self.assertIn('printf "%s\\n" "OnActiveSec=2min"', installer)
        self.assertTrue(installer.rstrip().endswith('{ main "$@"; exit; }'))


if __name__ == "__main__":
    unittest.main()
