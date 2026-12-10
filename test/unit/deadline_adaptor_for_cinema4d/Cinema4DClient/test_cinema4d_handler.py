# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call, patch

import pytest

from deadline.cinema4d_adaptor.Cinema4DClient import cinema4d_handler
from deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler import (
    USE_CACHED_TEXT_KEY,
    Cinema4DHandler,
    progress_callback,
)

c4d = cinema4d_handler.c4d


def mock_map_path(path: str):
    pass


class TestProgress:
    def test_progress(self, capsys):
        progress_callback(0.5, 0)
        progress = capsys.readouterr()
        assert progress.out == "Progress update (Unknown progress type (0)): 50.0%\n"

    def test_progress_during_rendering(self, capsys):
        with patch.object(c4d, "RENDERPROGRESSTYPE_DURINGRENDERING", 0):
            progress_callback(0.5, 0)
            progress = capsys.readouterr()
            assert progress.out == "Progress update (during rendering): 50.0%\nALF_PROGRESS 50\n"

    def test_progress_clamped_to_100(self, capsys):
        """C4D can report progress > 1.0 during non-rendering phases (e.g. before rendering).
        The log output should be clamped to 100%."""
        progress_callback(1.33, 0)
        progress = capsys.readouterr()
        assert progress.out == "Progress update (Unknown progress type (0)): 100.0%\n"

    def test_progress_during_rendering_clamped_to_100(self, capsys):
        """ALF_PROGRESS should also be clamped to 100 if C4D reports > 1.0 during rendering."""
        with patch.object(c4d, "RENDERPROGRESSTYPE_DURINGRENDERING", 0):
            progress_callback(1.16, 0)
            progress = capsys.readouterr()
            assert progress.out == "Progress update (during rendering): 100.0%\nALF_PROGRESS 100\n"


class TestCinema4DHandler:
    def test_init(self):
        handler = Cinema4DHandler(mock_map_path)
        assert handler.take == "Main"

    @patch(
        "deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.GetAllAssetsNew"
    )
    def test_remap_assets_maps_assets_when_paths_are_unchanged(self, mock_get_all_assets: Mock):
        map_path = Mock(return_value="asset.png")
        handler = Cinema4DHandler(map_path)
        handler.doc = Mock()
        owner = Mock()

        def add_asset(_doc, allowDialogs, lastPath, assetList):
            assetList.append({"owner": owner, "paramId": 1, "filename": "asset.png"})

        mock_get_all_assets.side_effect = add_asset
        with patch.object(handler, "_pathmap_recognized_types", return_value=True) as mock_remap:
            handler._remap_assets()

        mock_get_all_assets.assert_called_once()
        map_path.assert_called_once_with("asset.png")
        mock_remap.assert_called_once_with(owner, 1, "asset.png", None, None, "asset.png")

    @pytest.mark.parametrize(
        "cache_filename",
        [
            "asset:///file_07ffd5bb398740e6~.rstexbin?name=mxn_carpet-001_4k_normal.jpg&db=07_Carpets_v01",
            "asset:///file_2e316c303b15a330~.rstexbin",
            "ASSET:///file_2e316c303b15a330~.RSTEXBIN",
        ],
    )
    @patch(
        "deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.GetAllAssetsNew"
    )
    def test_remap_assets_skips_redshift_texture_cache_assets(
        self, mock_get_all_assets: Mock, cache_filename: str
    ):
        """C4D 2027.1 reports the .rstexbin cache copy on the same node as its texture."""
        map_path = Mock(side_effect=lambda path: path)
        handler = Cinema4DHandler(map_path)
        handler.doc = Mock()
        owner = MagicMock()

        def add_assets(_doc, allowDialogs, lastPath, assetList):
            assetList.extend(
                [
                    {
                        "owner": owner,
                        "paramId": -1,
                        "filename": "asset:///file_07ffd5bb398740e6~.jpg?name=mxn_carpet-001_4k_normal.jpg",
                        "nodeSpace": "com.redshift3d.redshift4c4d.class.nodespace",
                        "nodePath": "texturesampler@node",
                    },
                    {
                        "owner": owner,
                        "paramId": -1,
                        "filename": cache_filename,
                        "nodeSpace": "com.redshift3d.redshift4c4d.class.nodespace",
                        "nodePath": "texturesampler@node",
                    },
                ]
            )

        mock_get_all_assets.side_effect = add_assets
        with patch.object(handler, "_pathmap_recognized_types", return_value=True) as mock_remap:
            handler._remap_assets()

        texture = "asset:///file_07ffd5bb398740e6~.jpg?name=mxn_carpet-001_4k_normal.jpg"
        map_path.assert_called_once_with(texture)
        mock_remap.assert_called_once()
        assert mock_remap.call_args.args[2] == texture

    @pytest.mark.parametrize(
        "texture_filename",
        [
            "/mnt/textures/carpet.rstexbin",
            "C:\\textures\\carpet.rstexbin",
            "asset:///local~.jpg?x=1",
        ],
    )
    @patch(
        "deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.GetAllAssetsNew"
    )
    def test_remap_assets_maps_other_rstexbin_references(
        self, mock_get_all_assets: Mock, texture_filename: str
    ):
        """Only the asset-database cache copies are skipped, not user texture files."""
        map_path = Mock(side_effect=lambda path: path)
        handler = Cinema4DHandler(map_path)
        handler.doc = Mock()
        owner = MagicMock()

        def add_asset(_doc, allowDialogs, lastPath, assetList):
            assetList.append({"owner": owner, "paramId": 1, "filename": texture_filename})

        mock_get_all_assets.side_effect = add_asset
        with patch.object(handler, "_pathmap_recognized_types", return_value=True) as mock_remap:
            handler._remap_assets()

        map_path.assert_called_once_with(texture_filename)
        mock_remap.assert_called_once()
        assert mock_remap.call_args.args[2] == texture_filename

    @pytest.mark.parametrize(
        "is_tracker,param_id,changes_path,expected_writes",
        [
            (True, 10500, False, 0),
            (True, 10500, True, 3),
            (False, 10500, False, 3),
            (True, 10501, False, 3),
        ],
    )
    @patch(
        "deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.GetAllAssetsNew"
    )
    def test_remap_assets_preserves_unchanged_tracker_footage(
        self, mock_get_all_assets, is_tracker, param_id, changes_path, expected_writes
    ):
        class Tracker(MagicMock):
            pass

        owner = Tracker() if is_tracker else MagicMock()
        filenames = [f"/scene/tex/footage_{frame:05d}.png" for frame in range(3)]
        map_path = Mock(
            side_effect=lambda path: path.replace("/scene/", "/worker/") if changes_path else path
        )
        handler = Cinema4DHandler(map_path)
        handler.doc = Mock()

        def add_assets(_doc, allowDialogs, lastPath, assetList):
            assetList.extend(
                {"owner": owner, "paramId": param_id, "filename": filename}
                for filename in filenames
            )

        mock_get_all_assets.side_effect = add_assets
        with (
            patch.object(c4d.modules.motiontracker, "MotionTrackerObject", Tracker),
            patch.object(handler, "_pathmap_recognized_types", return_value=False) as mock_remap,
            patch.object(handler, "_is_legacy_redshift_gv_node", return_value=False),
        ):
            handler._remap_assets()

        assert map_path.call_args_list == [call(filename) for filename in filenames]
        assert mock_remap.call_count == expected_writes
        assert owner.__setitem__.call_args_list == (
            [
                call(
                    param_id, filename.replace("/scene/", "/worker/") if changes_path else filename
                )
                for filename in filenames
            ]
            if expected_writes
            else []
        )

    @pytest.mark.parametrize(
        "modules",
        [
            SimpleNamespace(),
            SimpleNamespace(motiontracker=SimpleNamespace()),
            SimpleNamespace(motiontracker=SimpleNamespace(MotionTrackerObject=None)),
        ],
    )
    @patch(
        "deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.GetAllAssetsNew"
    )
    def test_remap_assets_falls_back_when_tracker_type_is_unavailable(
        self, mock_get_all_assets, modules
    ):
        owner = MagicMock()
        handler = Cinema4DHandler(lambda path: path)
        handler.doc = Mock()

        def add_asset(_doc, allowDialogs, lastPath, assetList):
            assetList.append({"owner": owner, "paramId": 10500, "filename": "footage.png"})

        mock_get_all_assets.side_effect = add_asset
        with (
            patch.object(c4d, "modules", modules),
            patch.object(handler, "_pathmap_recognized_types", return_value=False),
        ):
            handler._remap_assets()

        owner.__setitem__.assert_called_once_with(10500, "footage.png")

    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.os.path.isfile")
    def test_set_scene_file(self, mock_isfile: Mock):
        mock_isfile.return_value = True
        handler = Cinema4DHandler(mock_map_path)
        handler.set_scene_file({"scene_file": "file.c4d"})

    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.os.path.isfile")
    def test_set_scene_file_not_found(self, mock_isfile: Mock):
        mock_isfile.return_value = False
        handler = Cinema4DHandler(mock_map_path)
        with pytest.raises(FileNotFoundError):
            handler.set_scene_file({"scene_file": "file.c4d"})

    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.LoadDocument")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.os.path.isfile")
    def test_set_scene_file_load_document_fails(self, mock_isfile: Mock, mock_load: Mock):
        mock_isfile.return_value = True
        mock_load.return_value = None
        handler = Cinema4DHandler(mock_map_path)
        with pytest.raises(RuntimeError, match="Failed to load the scene file"):
            handler.set_scene_file({"scene_file": "file.c4d"})

    @patch(
        "deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.GetActiveDocument"
    )
    def test_set_take_not_found_raises_error(self, mock_get_doc: Mock):
        """Verify that set_take raises RuntimeError when the take name doesn't exist."""
        handler = Cinema4DHandler(mock_map_path)

        # Set up mock takes: "Main" and "A"
        mock_main_take = Mock()
        mock_main_take.GetName.return_value = "Main"
        mock_main_take.GetChildren.return_value = []

        mock_take_a = Mock()
        mock_take_a.GetName.return_value = "A"
        mock_take_a.GetChildren.return_value = []

        mock_take_data = Mock()
        mock_take_data.GetMainTake.return_value = mock_main_take
        mock_main_take.GetChildren.return_value = [mock_take_a]

        mock_doc = Mock()
        mock_doc.GetTakeData.return_value = mock_take_data
        mock_get_doc.return_value = mock_doc

        with pytest.raises(RuntimeError, match="Take not found: NonExistentTake"):
            handler.set_take({"take": "NonExistentTake"})

    @patch(
        "deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.GetActiveDocument"
    )
    def test_set_take_found_sets_take(self, mock_get_doc: Mock):
        """Verify that set_take correctly sets the take when it exists."""
        handler = Cinema4DHandler(mock_map_path)

        # Set up mock takes: "Main" and "A"
        mock_main_take = Mock()
        mock_main_take.GetName.return_value = "Main"
        mock_main_take.GetChildren.return_value = []

        mock_take_a = Mock()
        mock_take_a.GetName.return_value = "A"
        mock_take_a.GetChildren.return_value = []

        mock_take_data = Mock()
        mock_take_data.GetMainTake.return_value = mock_main_take
        mock_main_take.GetChildren.return_value = [mock_take_a]

        mock_doc = Mock()
        mock_doc.GetTakeData.return_value = mock_take_data
        mock_get_doc.return_value = mock_doc

        handler.set_take({"take": "A"})
        mock_take_data.SetCurrentTake.assert_called_once_with(mock_take_a)

    @patch(
        "deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.GetActiveDocument"
    )
    def test_set_take_from_non_parent_current_take(self, mock_get_doc: Mock):
        """Verify that set_take finds and sets a take even if the active take is not an ancestor of the target take."""
        handler = Cinema4DHandler(mock_map_path)

        # Hierarchy:
        #           Main
        #          /    \
        #     Take A   Take B
        #       |
        #    Take A1 (current active take)
        mock_main_take = Mock()
        mock_main_take.GetName.return_value = "Main"

        mock_take_a = Mock()
        mock_take_a.GetName.return_value = "Take A"

        mock_take_a1 = Mock()
        mock_take_a1.GetName.return_value = "Take A1"
        mock_take_a1.GetChildren.return_value = []

        mock_take_b = Mock()
        mock_take_b.GetName.return_value = "Take B"
        mock_take_b.GetChildren.return_value = []

        mock_main_take.GetChildren.return_value = [mock_take_a, mock_take_b]
        mock_take_a.GetChildren.return_value = [mock_take_a1]

        mock_take_data = Mock()
        # Current active take is Take A1 (which has no children)
        mock_take_data.GetCurrentTake.return_value = mock_take_a1
        # GetMainTake returns Main take, which roots the entire hierarchy
        mock_take_data.GetMainTake.return_value = mock_main_take

        mock_doc = Mock()
        mock_doc.GetTakeData.return_value = mock_take_data
        mock_get_doc.return_value = mock_doc

        # Setting take to "Take B" should succeed because search starts from GetMainTake()
        handler.set_take({"take": "Take B"})
        mock_take_data.SetCurrentTake.assert_called_once_with(mock_take_b)


class TestShouldCacheText:
    """Tests for the use_cached_text method"""

    @pytest.mark.parametrize("value", [True, 1, "1"])
    def test_should_cache_text_sets_truthy_values(self, value):
        """Tests that use_cached_text correctly sets use_cached_text to True for truthy values"""
        handler = Cinema4DHandler(mock_map_path)
        handler.use_cached_text({USE_CACHED_TEXT_KEY: value})
        assert handler.render_kwargs[USE_CACHED_TEXT_KEY] is True

    @pytest.mark.parametrize("value", [False, 0, "0"])
    def test_should_cache_text_sets_falsy_values(self, value):
        """Tests that use_cached_text correctly sets use_cached_text to False for falsy values"""
        handler = Cinema4DHandler(mock_map_path)
        handler.use_cached_text({USE_CACHED_TEXT_KEY: value})
        assert handler.render_kwargs[USE_CACHED_TEXT_KEY] is False

    def test_should_cache_text_defaults_to_false(self):
        """Tests that use_cached_text defaults to False when key is missing"""
        handler = Cinema4DHandler(mock_map_path)
        handler.use_cached_text({})
        assert handler.render_kwargs[USE_CACHED_TEXT_KEY] is False


class TestHasCachedText:
    """Tests for the _has_cached_text method"""

    def test_has_cached_text_returns_true_when_font_exists(self):
        """Tests that _has_cached_text returns True when a font is found"""
        handler = Cinema4DHandler(mock_map_path)

        # Create mock objects with fonts
        mock_font = Mock()
        mock_font_container = Mock()
        mock_font_container.GetFont.return_value = mock_font

        mock_object = Mock()
        mock_object.__getitem__ = Mock(return_value=mock_font_container)
        mock_object.GetChildren.return_value = []

        assert handler._has_cached_text([mock_object]) is True

    def test_has_cached_text_returns_false_when_no_font(self):
        """Tests that _has_cached_text returns False when no font is found"""
        handler = Cinema4DHandler(mock_map_path)

        # Create mock objects without fonts
        mock_font_container = Mock()
        mock_font_container.GetFont.return_value = None

        mock_object = Mock()
        mock_object.__getitem__ = Mock(return_value=mock_font_container)
        mock_object.GetChildren.return_value = []

        assert handler._has_cached_text([mock_object]) is False

    def test_has_cached_text_returns_false_when_no_objects(self):
        """Tests that _has_cached_text returns False when there are no objects"""
        handler = Cinema4DHandler(mock_map_path)

        mock_doc = Mock()
        mock_doc.GetObjects.return_value = []
        handler.doc = mock_doc

        assert handler._has_cached_text([]) is False

    def test_has_cached_text_returns_true_for_child_objects(self):
        """Tests that _has_cached_text returns True when child objects have fonts"""
        handler = Cinema4DHandler(mock_map_path)

        # Create mock child object with font
        mock_font = Mock()
        mock_child_font_container = Mock()
        mock_child_font_container.GetFont.return_value = mock_font

        mock_child_object = Mock()
        mock_child_object.__getitem__ = Mock(return_value=mock_child_font_container)
        mock_child_object.GetChildren.return_value = []

        # Create mock parent object without font but with child
        mock_parent_font_container = Mock()
        mock_parent_font_container.GetFont.return_value = None

        mock_parent_object = Mock()
        mock_parent_object.__getitem__ = Mock(return_value=mock_parent_font_container)
        mock_parent_object.GetChildren.return_value = [mock_child_object]

        mock_doc = Mock()
        mock_doc.GetObjects.return_value = [mock_parent_object]
        handler.doc = mock_doc

        assert handler._has_cached_text([mock_parent_object]) is True

    def test_has_cached_text_returns_true_for_nested_child_objects(self):
        """Tests that _has_cached_text returns True when deeply nested child objects have fonts"""
        handler = Cinema4DHandler(mock_map_path)

        # Create mock grandchild object with font
        mock_font = Mock()
        mock_grandchild_font_container = Mock()
        mock_grandchild_font_container.GetFont.return_value = mock_font

        mock_grandchild_object = Mock()
        mock_grandchild_object.__getitem__ = Mock(return_value=mock_grandchild_font_container)
        mock_grandchild_object.GetChildren.return_value = []

        # Create mock child object without font but with grandchild
        mock_child_font_container = Mock()
        mock_child_font_container.GetFont.return_value = None

        mock_child_object = Mock()
        mock_child_object.__getitem__ = Mock(return_value=mock_child_font_container)
        mock_child_object.GetChildren.return_value = [mock_grandchild_object]

        # Create mock parent object without font but with child
        mock_parent_font_container = Mock()
        mock_parent_font_container.GetFont.return_value = None

        mock_parent_object = Mock()
        mock_parent_object.__getitem__ = Mock(return_value=mock_parent_font_container)
        mock_parent_object.GetChildren.return_value = [mock_child_object]

        assert handler._has_cached_text([mock_parent_object]) is True


class TestGetAllTextObjects:
    """Tests for the _get_all_text_objects method"""

    def test_get_all_text_objects_returns_empty_list_when_no_objects(self):
        """Tests that _get_all_text_objects returns empty list when there are no objects"""
        handler = Cinema4DHandler(mock_map_path)

        result = handler._get_all_text_objects([])

        assert result == []

    def test_get_all_text_objects_returns_text_object(self):
        """Tests that _get_all_text_objects returns text objects with fonts"""
        handler = Cinema4DHandler(mock_map_path)

        # Create mock text object with font
        mock_font = Mock()
        mock_font_container = Mock()
        mock_font_container.GetFont.return_value = mock_font

        mock_text_object = Mock()
        mock_text_object.__getitem__ = Mock(return_value=mock_font_container)
        mock_text_object.GetChildren.return_value = []

        result = handler._get_all_text_objects([mock_text_object])

        assert len(result) == 1
        assert result[0] == mock_text_object

    def test_get_all_text_objects_returns_multiple_text_objects(self):
        """Tests that _get_all_text_objects returns multiple text objects"""
        handler = Cinema4DHandler(mock_map_path)

        # Create two mock text objects with fonts
        mock_font = Mock()
        mock_font_container = Mock()
        mock_font_container.GetFont.return_value = mock_font

        mock_text_object1 = Mock()
        mock_text_object1.__getitem__ = Mock(return_value=mock_font_container)
        mock_text_object1.GetChildren.return_value = []

        mock_text_object2 = Mock()
        mock_text_object2.__getitem__ = Mock(return_value=mock_font_container)
        mock_text_object2.GetChildren.return_value = []

        result = handler._get_all_text_objects([mock_text_object1, mock_text_object2])

        assert len(result) == 2
        assert mock_text_object1 in result
        assert mock_text_object2 in result

    def test_get_all_text_objects_skips_objects_without_fonts(self):
        """Tests that _get_all_text_objects skips objects without fonts"""
        handler = Cinema4DHandler(mock_map_path)

        # Create mock object without font
        mock_font_container = Mock()
        mock_font_container.GetFont.return_value = None

        mock_object = Mock()
        mock_object.__getitem__ = Mock(return_value=mock_font_container)
        mock_object.GetChildren.return_value = []

        result = handler._get_all_text_objects([mock_object])

        assert result == []

    def test_get_all_text_objects_finds_text_in_child_objects(self):
        """Tests that _get_all_text_objects recursively finds text objects in children"""
        handler = Cinema4DHandler(mock_map_path)

        # Create mock child text object with font
        mock_font = Mock()
        mock_font_container = Mock()
        mock_font_container.GetFont.return_value = mock_font

        mock_child_text_object = Mock()
        mock_child_text_object.__getitem__ = Mock(return_value=mock_font_container)
        mock_child_text_object.GetChildren.return_value = []

        # Create mock parent object without font but with child
        mock_parent_font_container = Mock()
        mock_parent_font_container.GetFont.return_value = None

        mock_parent_object = Mock()
        mock_parent_object.__getitem__ = Mock(return_value=mock_parent_font_container)
        mock_parent_object.GetChildren.return_value = [mock_child_text_object]

        result = handler._get_all_text_objects([mock_parent_object])

        assert len(result) == 1
        assert result[0] == mock_child_text_object

    def test_get_all_text_objects_finds_text_in_nested_children(self):
        """Tests that _get_all_text_objects recursively finds text objects in deeply nested children"""
        handler = Cinema4DHandler(mock_map_path)

        # Create mock grandchild text object with font
        mock_font = Mock()
        mock_font_container = Mock()
        mock_font_container.GetFont.return_value = mock_font

        mock_grandchild_text_object = Mock()
        mock_grandchild_text_object.__getitem__ = Mock(return_value=mock_font_container)
        mock_grandchild_text_object.GetChildren.return_value = []

        # Create mock child object without font but with grandchild
        mock_child_font_container = Mock()
        mock_child_font_container.GetFont.return_value = None

        mock_child_object = Mock()
        mock_child_object.__getitem__ = Mock(return_value=mock_child_font_container)
        mock_child_object.GetChildren.return_value = [mock_grandchild_text_object]

        # Create mock parent object without font but with child
        mock_parent_font_container = Mock()
        mock_parent_font_container.GetFont.return_value = None

        mock_parent_object = Mock()
        mock_parent_object.__getitem__ = Mock(return_value=mock_parent_font_container)
        mock_parent_object.GetChildren.return_value = [mock_child_object]

        result = handler._get_all_text_objects([mock_parent_object])

        assert len(result) == 1
        assert result[0] == mock_grandchild_text_object

    def test_get_all_text_objects_finds_parent_and_child_text_objects(self):
        """Tests that _get_all_text_objects finds both parent and child text objects when both have fonts"""
        handler = Cinema4DHandler(mock_map_path)

        # Create mock font
        mock_font = Mock()
        mock_font_container = Mock()
        mock_font_container.GetFont.return_value = mock_font

        # Create mock child text object with font
        mock_child_text_object = Mock()
        mock_child_text_object.__getitem__ = Mock(return_value=mock_font_container)
        mock_child_text_object.GetChildren.return_value = []

        # Create mock parent text object with font and child
        mock_parent_text_object = Mock()
        mock_parent_text_object.__getitem__ = Mock(return_value=mock_font_container)
        mock_parent_text_object.GetChildren.return_value = [mock_child_text_object]

        result = handler._get_all_text_objects([mock_parent_text_object])

        # Both parent and child should be returned since both have fonts
        assert len(result) == 2
        assert mock_parent_text_object in result
        assert mock_child_text_object in result

    def test_get_all_text_objects_returns_children_after_parents(self):
        """Tests that _get_all_text_objects returns children at higher indices than their parents"""
        handler = Cinema4DHandler(mock_map_path)

        # Create mock font
        mock_font = Mock()
        mock_font_container = Mock()
        mock_font_container.GetFont.return_value = mock_font

        # Create mock child text object with font
        mock_child_text_object = Mock()
        mock_child_text_object.__getitem__ = Mock(return_value=mock_font_container)
        mock_child_text_object.GetChildren.return_value = []

        # Create mock parent text object with font and child
        mock_parent_text_object = Mock()
        mock_parent_text_object.__getitem__ = Mock(return_value=mock_font_container)
        mock_parent_text_object.GetChildren.return_value = [mock_child_text_object]

        result = handler._get_all_text_objects([mock_parent_text_object])

        # Verify parent comes before child in the list
        assert len(result) == 2
        parent_index = result.index(mock_parent_text_object)
        child_index = result.index(mock_child_text_object)
        assert parent_index < child_index, "Parent should appear before child in the list"

    def test_get_all_text_objects_returns_multiple_children_after_parent(self):
        """Tests that _get_all_text_objects returns multiple children after their parent"""
        handler = Cinema4DHandler(mock_map_path)

        # Create mock font
        mock_font = Mock()
        mock_font_container = Mock()
        mock_font_container.GetFont.return_value = mock_font

        # Create mock child text objects with fonts
        mock_child1 = Mock()
        mock_child1.__getitem__ = Mock(return_value=mock_font_container)
        mock_child1.GetChildren.return_value = []

        mock_child2 = Mock()
        mock_child2.__getitem__ = Mock(return_value=mock_font_container)
        mock_child2.GetChildren.return_value = []

        # Create mock parent text object with font and children
        mock_parent = Mock()
        mock_parent.__getitem__ = Mock(return_value=mock_font_container)
        mock_parent.GetChildren.return_value = [mock_child1, mock_child2]

        result = handler._get_all_text_objects([mock_parent])

        # Verify parent comes before all children
        assert len(result) == 3
        parent_index = result.index(mock_parent)
        child1_index = result.index(mock_child1)
        child2_index = result.index(mock_child2)
        assert parent_index < child1_index, "Parent should appear before child1"
        assert parent_index < child2_index, "Parent should appear before child2"

    def test_get_all_text_objects_returns_nested_children_after_all_ancestors(self):
        """Tests that _get_all_text_objects returns deeply nested children after all their ancestors"""
        handler = Cinema4DHandler(mock_map_path)

        # Create mock font
        mock_font = Mock()
        mock_font_container = Mock()
        mock_font_container.GetFont.return_value = mock_font

        # Create mock grandchild text object with font
        mock_grandchild = Mock()
        mock_grandchild.__getitem__ = Mock(return_value=mock_font_container)
        mock_grandchild.GetChildren.return_value = []

        # Create mock child text object with font and grandchild
        mock_child = Mock()
        mock_child.__getitem__ = Mock(return_value=mock_font_container)
        mock_child.GetChildren.return_value = [mock_grandchild]

        # Create mock parent text object with font and child
        mock_parent = Mock()
        mock_parent.__getitem__ = Mock(return_value=mock_font_container)
        mock_parent.GetChildren.return_value = [mock_child]

        result = handler._get_all_text_objects([mock_parent])

        # Verify ordering: parent < child < grandchild
        assert len(result) == 3
        parent_index = result.index(mock_parent)
        child_index = result.index(mock_child)
        grandchild_index = result.index(mock_grandchild)
        assert (
            parent_index < child_index < grandchild_index
        ), "Objects should be ordered: parent, child, grandchild"

    def test_get_all_text_objects_returns_siblings_in_order_after_parent(self):
        """Tests that _get_all_text_objects maintains sibling order and places all siblings after their parent"""
        handler = Cinema4DHandler(mock_map_path)

        # Create mock font
        mock_font = Mock()
        mock_font_container = Mock()
        mock_font_container.GetFont.return_value = mock_font

        # Create two parent objects with children
        mock_child1_parent1 = Mock()
        mock_child1_parent1.__getitem__ = Mock(return_value=mock_font_container)
        mock_child1_parent1.GetChildren.return_value = []

        mock_parent1 = Mock()
        mock_parent1.__getitem__ = Mock(return_value=mock_font_container)
        mock_parent1.GetChildren.return_value = [mock_child1_parent1]

        mock_child1_parent2 = Mock()
        mock_child1_parent2.__getitem__ = Mock(return_value=mock_font_container)
        mock_child1_parent2.GetChildren.return_value = []

        mock_parent2 = Mock()
        mock_parent2.__getitem__ = Mock(return_value=mock_font_container)
        mock_parent2.GetChildren.return_value = [mock_child1_parent2]

        result = handler._get_all_text_objects([mock_parent1, mock_parent2])

        # Verify ordering: parent1 < child1_parent1 < parent2 < child1_parent2
        assert len(result) == 4
        parent1_index = result.index(mock_parent1)
        child1_parent1_index = result.index(mock_child1_parent1)
        parent2_index = result.index(mock_parent2)
        child1_parent2_index = result.index(mock_child1_parent2)

        assert parent1_index < child1_parent1_index, "Parent1 should appear before its child"
        assert child1_parent1_index < parent2_index, "Parent1's child should appear before parent2"
        assert parent2_index < child1_parent2_index, "Parent2 should appear before its child"


class TestCacheTextIfNeeded:
    """Tests for the _cache_text_if_needed method"""

    def test_cache_text_returns_false_when_not_enabled(self):
        """Tests that _cache_text_if_needed returns False when use_cached_text is not enabled"""
        handler = Cinema4DHandler(mock_map_path)
        handler.render_kwargs = {}

        mock_frame_time = Mock()
        result = handler._cache_text_if_needed(mock_frame_time)

        assert result is False

    def test_cache_text_returns_false_when_deactivated(self):
        """Tests that _cache_text_if_needed returns False when use_cached_text is False"""
        handler = Cinema4DHandler(mock_map_path)
        handler.render_kwargs = {USE_CACHED_TEXT_KEY: False}

        mock_frame_time = Mock()
        result = handler._cache_text_if_needed(mock_frame_time)

        assert result is False

    def test_cache_text_returns_false_when_no_fonts(self, capsys):
        """Tests that _cache_text_if_needed returns False when no fonts are found"""
        handler = Cinema4DHandler(mock_map_path)
        handler.render_kwargs = {USE_CACHED_TEXT_KEY: True}

        mock_doc = Mock()
        mock_doc.GetObjects.return_value = []
        handler.doc = mock_doc

        mock_frame_time = Mock()
        result = handler._cache_text_if_needed(mock_frame_time)

        assert result is False
        captured = capsys.readouterr()
        assert "No fonts were found in the scene" in captured.out

    @patch(
        "deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.SetDocumentTime"
    )
    @patch(
        "deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.utils.SendModelingCommand"
    )
    def test_cache_text_converts_text_to_polygons(
        self, mock_send_modeling_command: Mock, mock_set_document_time: Mock, capsys
    ):
        """Tests that _cache_text_if_needed converts text objects to polygons on Linux"""
        handler = Cinema4DHandler(mock_map_path)
        handler.render_kwargs = {USE_CACHED_TEXT_KEY: True, "frame": 42}

        # Create mock font and text objects
        mock_font = Mock()
        mock_font_container = Mock()
        mock_font_container.GetFont.return_value = mock_font

        mock_text_object = Mock()
        mock_text_object.__getitem__ = Mock(return_value=mock_font_container)
        mock_text_object.GetChildren.return_value = []

        mock_doc = Mock()
        mock_doc.GetObjects.return_value = [mock_text_object]
        mock_doc.ExecutePasses = Mock()
        handler.doc = mock_doc

        mock_frame_time = Mock()
        result = handler._cache_text_if_needed(mock_frame_time)

        assert result is True
        mock_set_document_time.assert_called_once_with(mock_doc, mock_frame_time)
        mock_doc.ExecutePasses.assert_called_once()
        mock_send_modeling_command.assert_called_once()

        captured = capsys.readouterr()
        assert "Fonts were found in the scene" in captured.out
        assert "Converting all parameterized text objects to polygons" in captured.out
        assert "Successfully converted all text objects to polygons" in captured.out

    @patch(
        "deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.SetDocumentTime"
    )
    def test_cache_text_returns_false_when_no_text_objects_after_animation(
        self, mock_set_document_time: Mock, capsys
    ):
        """Tests that _cache_text_if_needed returns False when no text objects exist after animation"""
        handler = Cinema4DHandler(mock_map_path)
        handler.render_kwargs = {USE_CACHED_TEXT_KEY: True, "frame": 42}

        # Create mock font for initial check
        mock_font = Mock()
        mock_font_container = Mock()
        mock_font_container.GetFont.return_value = mock_font

        mock_text_object = Mock()
        mock_text_object.__getitem__ = Mock(return_value=mock_font_container)

        # First call returns text object, second call (after animation) returns empty
        mock_doc = Mock()
        mock_doc.GetObjects.side_effect = [[mock_text_object], []]
        mock_doc.ExecutePasses = Mock()
        handler.doc = mock_doc

        mock_frame_time = Mock()
        result = handler._cache_text_if_needed(mock_frame_time)

        assert result is False
        captured = capsys.readouterr()
        assert "No text objects were found in the scene after animation" in captured.out


class TestReloadDocument:
    """Tests for the _reload_document method"""

    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.KillDocument")
    @patch(
        "deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.GetActiveDocument"
    )
    def test_reload_document_calls_actions(
        self, mock_get_active_doc: Mock, mock_kill_document: Mock
    ):
        """Tests that _reload_document kills the document and reloads necessary actions"""
        handler = Cinema4DHandler(mock_map_path)

        # Set up render_kwargs with actions to reload
        handler.render_kwargs = {
            "scene_file": "test.c4d",
            "take": "Main",
            "output_path": "/output",
            "multi_pass_path": "/multipass",
        }

        # Mock the action_dict methods to avoid actual file operations
        mock_scene_file = Mock()
        mock_take = Mock()
        mock_output_path = Mock()
        mock_multi_pass_path = Mock()
        handler.action_dict["scene_file"] = mock_scene_file
        handler.action_dict["take"] = mock_take
        handler.action_dict["output_path"] = mock_output_path
        handler.action_dict["multi_pass_path"] = mock_multi_pass_path

        mock_doc = Mock()
        mock_get_active_doc.return_value = mock_doc

        handler._reload_document()

        mock_kill_document.assert_called_once_with(mock_doc)
        mock_scene_file.assert_called_once_with({"scene_file": "test.c4d"})
        mock_take.assert_called_once_with({"take": "Main"})
        mock_output_path.assert_called_once_with({"output_path": "/output"})
        mock_multi_pass_path.assert_called_once_with({"multi_pass_path": "/multipass"})

    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.KillDocument")
    @patch(
        "deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.GetActiveDocument"
    )
    def test_reload_document_only_reloads_existing_actions(
        self, mock_get_active_doc: Mock, mock_kill_document: Mock
    ):
        """Tests that _reload_document only reloads actions that exist in render_kwargs"""
        handler = Cinema4DHandler(mock_map_path)

        # Set up render_kwargs with only some actions
        handler.render_kwargs = {
            "scene_file": "test.c4d",
        }

        # Mock the action_dict methods
        mock_scene_file = Mock()
        mock_take = Mock()
        mock_output_path = Mock()
        mock_multi_pass_path = Mock()
        handler.action_dict["scene_file"] = mock_scene_file
        handler.action_dict["take"] = mock_take
        handler.action_dict["output_path"] = mock_output_path
        handler.action_dict["multi_pass_path"] = mock_multi_pass_path

        mock_doc = Mock()
        mock_get_active_doc.return_value = mock_doc

        handler._reload_document()

        mock_kill_document.assert_called_once_with(mock_doc)
        mock_scene_file.assert_called_once_with({"scene_file": "test.c4d"})
        mock_take.assert_not_called()
        mock_output_path.assert_not_called()
        mock_multi_pass_path.assert_not_called()


class TestStartRenderWithTextCaching:
    """Tests for start_render method with text caching functionality"""

    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.RenderDocument")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.bitmaps.MultipassBitmap")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.BaseTime")
    def test_start_render_reloads_document_when_text_was_cached(
        self, mock_base_time: Mock, mock_bitmap: Mock, mock_render_document: Mock
    ):
        """Tests that start_render reloads the document when text was cached in previous frame"""
        handler = Cinema4DHandler(mock_map_path)
        handler.cached_text_was_used_in_previous_frame = True

        # Set up mock document and render data
        mock_doc = Mock()
        mock_render_data = MagicMock()
        mock_render_data.GetDataInstance = Mock(return_value=MagicMock())
        mock_doc.GetActiveRenderData.return_value = mock_render_data
        mock_doc.GetFps.return_value = 30
        handler.doc = mock_doc

        mock_render_document.return_value = c4d.RENDERRESULT_OK

        with (
            patch.object(handler, "_reload_document") as mock_reload,
            patch.object(handler, "_cache_text_if_needed", return_value=False),
        ):
            handler.start_render({"frame": 1})

        mock_reload.assert_called_once()

    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.RenderDocument")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.bitmaps.MultipassBitmap")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.BaseTime")
    def test_start_render_does_not_reload_when_text_not_cached(
        self, mock_base_time: Mock, mock_bitmap: Mock, mock_render_document: Mock
    ):
        """Tests that start_render does not reload the document when text was not cached"""
        handler = Cinema4DHandler(mock_map_path)
        handler.cached_text_was_used_in_previous_frame = False

        # Set up mock document and render data
        mock_doc = Mock()
        mock_render_data = MagicMock()
        mock_render_data.GetDataInstance = Mock(return_value=MagicMock())
        mock_doc.GetActiveRenderData.return_value = mock_render_data
        mock_doc.GetFps.return_value = 30
        handler.doc = mock_doc

        mock_render_document.return_value = c4d.RENDERRESULT_OK

        with (
            patch.object(handler, "_reload_document") as mock_reload,
            patch.object(handler, "_cache_text_if_needed", return_value=False),
        ):
            handler.start_render({"frame": 1})

        mock_reload.assert_not_called()

    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.RenderDocument")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.bitmaps.MultipassBitmap")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.BaseTime")
    def test_start_render_updates_text_was_cached_flag(
        self, mock_base_time: Mock, mock_bitmap: Mock, mock_render_document: Mock
    ):
        """Tests that start_render updates the cached_text_was_used_in_previous_frame flag based on _cache_text_if_needed result"""
        handler = Cinema4DHandler(mock_map_path)
        handler.cached_text_was_used_in_previous_frame = False

        # Set up mock document and render data
        mock_doc = Mock()
        mock_render_data = MagicMock()
        mock_render_data.GetDataInstance = Mock(return_value=MagicMock())
        mock_doc.GetActiveRenderData.return_value = mock_render_data
        mock_doc.GetFps.return_value = 30
        handler.doc = mock_doc

        mock_render_document.return_value = c4d.RENDERRESULT_OK

        # First call: _cache_text_if_needed returns True
        with (
            patch.object(handler, "_reload_document"),
            patch.object(handler, "_cache_text_if_needed", return_value=True),
        ):
            handler.start_render({"frame": 1})

        assert handler.cached_text_was_used_in_previous_frame is True

        # Second call: _cache_text_if_needed returns False (no text to cache this time)
        with (
            patch.object(handler, "_reload_document"),
            patch.object(handler, "_cache_text_if_needed", return_value=False),
        ):
            handler.start_render({"frame": 1})

        assert handler.cached_text_was_used_in_previous_frame is False


class TestParseFrameRange:
    """Tests for Cinema4DHandler._parse_frame_range"""

    def test_single_frame_int(self):
        assert Cinema4DHandler._parse_frame_range(5) == (5, 5)

    def test_single_frame_string(self):
        assert Cinema4DHandler._parse_frame_range("5") == (5, 5)

    def test_contiguous_range(self):
        assert Cinema4DHandler._parse_frame_range("1-10") == (1, 10)

    def test_single_frame_range(self):
        assert Cinema4DHandler._parse_frame_range("5-5") == (5, 5)


class TestStartRenderChunkRange:
    """Tests that start_render correctly handles chunk frame ranges"""

    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.RenderDocument")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.bitmaps.MultipassBitmap")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.BaseTime")
    def test_start_render_with_chunk_range(
        self, mock_base_time: Mock, mock_bitmap: Mock, mock_render_document: Mock
    ):
        """Tests that start_render sets FRAMEFROM and FRAMETO from a chunk range"""
        handler = Cinema4DHandler(mock_map_path)
        handler.cached_text_was_used_in_previous_frame = False

        mock_doc = Mock()
        mock_render_data = MagicMock()

        def mock_getitem(self, key):
            if key == c4d.RDATA_FRAMERATE:
                return 24
            return MagicMock()

        mock_render_data.__getitem__ = mock_getitem
        mock_render_data.GetDataInstance = Mock(return_value=MagicMock())
        mock_doc.GetActiveRenderData.return_value = mock_render_data
        handler.doc = mock_doc

        mock_render_document.return_value = c4d.RENDERRESULT_OK

        with patch.object(handler, "_cache_text_if_needed", return_value=False):
            handler.start_render({"frame": "10-20"})

        # FRAMEFROM should be called with start frame, FRAMETO with end frame
        # BaseTime is called as BaseTime(frame, fps) using RDATA_FRAMERATE (24)
        start_frame, end_frame, fps = 10, 20, 24
        calls = mock_base_time.call_args_list
        assert (start_frame, fps) in [c.args for c in calls]
        assert (end_frame, fps) in [c.args for c in calls]

    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.RenderDocument")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.bitmaps.MultipassBitmap")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.BaseTime")
    def test_start_render_uses_single_range_for_unsupported_output_format(
        self, mock_base_time: Mock, mock_bitmap: Mock, mock_render_document: Mock
    ):
        """Unsupported formats, including movies, must not be split into one render per frame."""
        handler = Cinema4DHandler(mock_map_path)
        values = {
            c4d.RDATA_FRAMERATE: 24,
            c4d.RDATA_PATH: "",
            c4d.RDATA_MULTIPASS_SAVEIMAGE: False,
            c4d.RDATA_XRES: 1920,
            c4d.RDATA_YRES: 1080,
            c4d.RDATA_SAVEIMAGE: True,
            c4d.RDATA_FORMAT: c4d.FILTER_MOVIE,
            c4d.RDATA_FORMATDEPTH: c4d.RDATA_FORMATDEPTH_8,
        }
        mock_render_data = MagicMock()
        mock_render_data.__getitem__.side_effect = values.__getitem__
        mock_render_data.__setitem__.side_effect = values.__setitem__
        mock_render_data.GetDataInstance.return_value = MagicMock()

        mock_doc = Mock()
        mock_doc.GetActiveRenderData.return_value = mock_render_data
        handler.doc = mock_doc
        mock_render_document.return_value = c4d.RENDERRESULT_OK

        with patch.object(handler, "_cache_text_if_needed", return_value=False):
            handler.start_render({"frame": "10-20"})

        mock_render_document.assert_called_once()
        mock_bitmap.assert_called_once_with(1920, 1080, c4d.COLORMODE_RGB)
        assert (10, 24) in [call.args for call in mock_base_time.call_args_list]
        assert (20, 24) in [call.args for call in mock_base_time.call_args_list]


class TestStartRenderFloatOcio:
    """Tests the non-tile 32-bit float OCIO workaround in start_render (issue #540).

    32-bit float renders run with RDATA_BAKE_OCIO_VIEW_TRANSFORM_RENDER disabled
    so RenderDocument's save keeps the output scene-linear, and the flag is
    restored afterwards (the document is reused across renders in a session).
    """

    def _make_handler(self, format_depth=None, multipass=False):
        handler = Cinema4DHandler(mock_map_path)
        handler.cached_text_was_used_in_previous_frame = False
        mock_doc = Mock()
        mock_render_data = MagicMock()
        depth = format_depth if format_depth is not None else c4d.RDATA_FORMATDEPTH_32

        def mock_getitem(self, key):
            if key == c4d.RDATA_FRAMERATE:
                return 24
            if key == c4d.RDATA_FORMATDEPTH:
                return depth
            if key == c4d.RDATA_FORMAT:
                # a real, FORMAT_MAP-known format: the 8-bit per-frame path is
                # gated on it since #555
                return c4d.FILTER_PNG
            if key == c4d.RDATA_MULTIPASS_SAVEIMAGE:
                return multipass
            return MagicMock()

        mock_render_data.__getitem__ = mock_getitem
        rd = MagicMock()
        mock_render_data.GetDataInstance.return_value = rd
        mock_doc.GetActiveRenderData.return_value = mock_render_data
        handler.doc = mock_doc
        return handler, rd

    def _bake_flag_set_calls(self, rd):
        return [
            c.args
            for c in rd.__setitem__.call_args_list
            if c.args[0] == c4d.RDATA_BAKE_OCIO_VIEW_TRANSFORM_RENDER
        ]

    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.RenderDocument")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.bitmaps.MultipassBitmap")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.BaseTime")
    def test_disables_bake_flag_during_render_and_restores_it(
        self, mock_base_time: Mock, mock_bitmap: Mock, mock_render_document: Mock
    ):
        handler, rd = self._make_handler()
        orig_value = rd.GetBool.return_value
        flag_at_render_time = {}

        def render_doc(*args, **kwargs):
            calls = self._bake_flag_set_calls(rd)
            flag_at_render_time["value"] = calls[-1][1] if calls else "never set"
            return c4d.RENDERRESULT_OK

        mock_render_document.side_effect = render_doc

        with patch.object(handler, "_cache_text_if_needed", return_value=False):
            handler.start_render({"frame": "5"})

        # the render ran with the bake disabled...
        assert flag_at_render_time["value"] is False
        # ...and the original value was restored afterwards
        assert self._bake_flag_set_calls(rd)[-1] == (
            c4d.RDATA_BAKE_OCIO_VIEW_TRANSFORM_RENDER,
            orig_value,
        )

    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.RenderDocument")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.bitmaps.MultipassBitmap")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.BaseTime")
    def test_restores_bake_flag_when_render_raises(
        self, mock_base_time: Mock, mock_bitmap: Mock, mock_render_document: Mock
    ):
        handler, rd = self._make_handler()
        orig_value = rd.GetBool.return_value
        mock_render_document.side_effect = RuntimeError("render exploded")

        with (
            patch.object(handler, "_cache_text_if_needed", return_value=False),
            pytest.raises(RuntimeError, match="render exploded"),
        ):
            handler.start_render({"frame": "5"})

        assert self._bake_flag_set_calls(rd)[-1] == (
            c4d.RDATA_BAKE_OCIO_VIEW_TRANSFORM_RENDER,
            orig_value,
        )

    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.RenderDocument")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.bitmaps.MultipassBitmap")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.BaseTime")
    def test_restores_bake_flag_when_log_after_disable_raises(
        self, mock_base_time: Mock, mock_bitmap: Mock, mock_render_document: Mock
    ):
        """A failure between disabling the flag and the render (e.g. a broken
        stdout pipe in the log line) must still restore the flag, or later
        non-tile renders in the session write un-tone-mapped output."""
        handler, rd = self._make_handler()
        orig_value = rd.GetBool.return_value
        mock_render_document.return_value = c4d.RENDERRESULT_OK

        with (
            patch.object(handler, "_cache_text_if_needed", return_value=False),
            patch("builtins.print", side_effect=BrokenPipeError("stdout closed")),
            pytest.raises(BrokenPipeError, match="stdout closed"),
        ):
            handler.start_render({"frame": "5"})

        assert self._bake_flag_set_calls(rd)[-1] == (
            c4d.RDATA_BAKE_OCIO_VIEW_TRANSFORM_RENDER,
            orig_value,
        )

    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.RenderDocument")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.bitmaps.MultipassBitmap")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.BaseTime")
    def test_noop_when_bake_flag_attribute_missing(
        self, mock_base_time: Mock, mock_bitmap: Mock, mock_render_document: Mock
    ):
        """Older Cinema 4D (pre-2025.2) has no RDATA_BAKE_OCIO_VIEW_TRANSFORM_RENDER."""
        handler, rd = self._make_handler()
        mock_render_document.return_value = c4d.RENDERRESULT_OK

        saved = c4d.RDATA_BAKE_OCIO_VIEW_TRANSFORM_RENDER
        del c4d.RDATA_BAKE_OCIO_VIEW_TRANSFORM_RENDER
        try:
            with patch.object(handler, "_cache_text_if_needed", return_value=False):
                handler.start_render({"frame": "5"})
        finally:
            c4d.RDATA_BAKE_OCIO_VIEW_TRANSFORM_RENDER = saved

        rd.GetBool.assert_not_called()

    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.RenderDocument")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.bitmaps.MultipassBitmap")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.BaseTime")
    def test_16bit_output_does_not_trigger_float_workaround(
        self, mock_base_time: Mock, mock_bitmap: Mock, mock_render_document: Mock
    ):
        """16-bit depth must not trigger the workaround (integer formats; C4D rejects 16-bit depth on EXR, so half EXR cannot reach this state)."""
        handler, rd = self._make_handler(format_depth=c4d.RDATA_FORMATDEPTH_16)
        mock_render_document.return_value = c4d.RENDERRESULT_OK

        with patch.object(handler, "_cache_text_if_needed", return_value=False):
            handler.start_render({"frame": "5"})

        rd.GetBool.assert_not_called()
        assert self._bake_flag_set_calls(rd) == []

    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.ocio_bake")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.RenderDocument")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.bitmaps.MultipassBitmap")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.BaseTime")
    def test_8bit_output_takes_bake_path_not_float_workaround(
        self,
        mock_base_time: Mock,
        mock_bitmap: Mock,
        mock_render_document: Mock,
        mock_ocio_bake: Mock,
    ):
        """8-bit output takes the bake_ocio branch (manual re-bake), not this workaround."""
        handler, _rd = self._make_handler(format_depth=c4d.RDATA_FORMATDEPTH_8)
        mock_render_document.return_value = c4d.RENDERRESULT_OK

        with patch.object(handler, "_cache_text_if_needed", return_value=False):
            handler.start_render({"frame": "5"})

        mock_ocio_bake.bake_full_frame_beauty.assert_called_once()

    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.tile_rendering")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.RenderDocument")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.BaseTime")
    def test_tile_render_does_not_touch_bake_flag(
        self, mock_base_time: Mock, mock_render_document: Mock, mock_tile_rendering: Mock
    ):
        """The float workaround must not fire for tile renders; the handler leaves
        the flag untouched and delegates to tile_rendering."""
        handler, rd = self._make_handler()
        mock_render_document.return_value = c4d.RENDERRESULT_OK

        with patch.object(handler, "_cache_text_if_needed", return_value=False):
            handler.start_render({"frame": "5", "tile_action": "render"})

        rd.GetBool.assert_not_called()
        assert self._bake_flag_set_calls(rd) == []
        mock_tile_rendering.setup_tile_render.assert_called_once()
        mock_tile_rendering.finalize_tile_render.assert_called_once()

    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.bitmaps.MultipassBitmap")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.tile_rendering")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.RenderDocument")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.BaseTime")
    def test_float_tile_uses_cheap_rgb_sink(
        self,
        mock_base_time: Mock,
        mock_render_document: Mock,
        mock_tile_rendering: Mock,
        mock_bitmap: Mock,
    ):
        """Float tile (internal_save_base set): the render bitmap is a write-only
        sink, so use a cheap RGB MultipassBitmap, not the expensive RGBf one."""
        handler, _rd = self._make_handler()
        mock_render_document.return_value = c4d.RENDERRESULT_OK
        mock_tile_rendering.setup_tile_render.return_value = Mock(internal_save_base="/tmp/x/tile_")

        with patch.object(handler, "_cache_text_if_needed", return_value=False):
            handler.start_render({"frame": "5", "tile_action": "render"})

        mock_bitmap.assert_called_once_with(1, 1, c4d.COLORMODE_RGB)
        mock_tile_rendering.create_tile_bitmap.assert_not_called()

    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.bitmaps.MultipassBitmap")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.tile_rendering")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.RenderDocument")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.BaseTime")
    def test_float_tile_with_multipass_keeps_rich_bitmap(
        self,
        mock_base_time: Mock,
        mock_render_document: Mock,
        mock_tile_rendering: Mock,
        mock_bitmap: Mock,
    ):
        """Float tile WITH multi-pass saving: C4D writes the multi-pass layers
        from this bitmap, so keep create_tile_bitmap (RGBf+alpha) -- a plain RGB
        sink would drop the alpha pass."""
        handler, _rd = self._make_handler(multipass=True)
        mock_render_document.return_value = c4d.RENDERRESULT_OK
        mock_tile_rendering.setup_tile_render.return_value = Mock(internal_save_base="/tmp/x/tile_")

        with patch.object(handler, "_cache_text_if_needed", return_value=False):
            handler.start_render({"frame": "5", "tile_action": "render"})

        mock_tile_rendering.create_tile_bitmap.assert_called_once_with(1, 1)
        mock_bitmap.assert_not_called()

    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.bitmaps.MultipassBitmap")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.tile_rendering")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.RenderDocument")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.BaseTime")
    def test_non_float_tile_uses_create_tile_bitmap(
        self,
        mock_base_time: Mock,
        mock_render_document: Mock,
        mock_tile_rendering: Mock,
        mock_bitmap: Mock,
    ):
        """8-bit tile (no internal_save_base): keep create_tile_bitmap, whose
        RGBf+alpha bitmap the manual bake/crop path still needs."""
        handler, _rd = self._make_handler()
        mock_render_document.return_value = c4d.RENDERRESULT_OK
        mock_tile_rendering.setup_tile_render.return_value = Mock(internal_save_base="")

        with patch.object(handler, "_cache_text_if_needed", return_value=False):
            handler.start_render({"frame": "5", "tile_action": "render"})

        mock_tile_rendering.create_tile_bitmap.assert_called_once_with(1, 1)
        mock_bitmap.assert_not_called()

    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.tile_rendering")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.RenderDocument")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.BaseTime")
    def test_failed_tile_render_restores_setup_state(
        self, mock_base_time: Mock, mock_render_document: Mock, mock_tile_rendering: Mock
    ):
        """A failed tile render must restore setup state since finalize never runs."""
        handler, _rd = self._make_handler()
        mock_render_document.return_value = MagicMock()  # not RENDERRESULT_OK

        with (
            patch.object(handler, "_cache_text_if_needed", return_value=False),
            pytest.raises(RuntimeError),
        ):
            handler.start_render({"frame": "5", "tile_action": "render"})

        mock_tile_rendering.restore_tile_render_state.assert_called_once()
        mock_tile_rendering.finalize_tile_render.assert_not_called()

    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.tile_rendering")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.documents.RenderDocument")
    @patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d.BaseTime")
    def test_tile_render_exception_restores_setup_state(
        self, mock_base_time: Mock, mock_render_document: Mock, mock_tile_rendering: Mock
    ):
        """An exception out of RenderDocument itself must also restore setup state."""
        handler, _rd = self._make_handler()
        mock_render_document.side_effect = RuntimeError("render exploded")

        with (
            patch.object(handler, "_cache_text_if_needed", return_value=False),
            pytest.raises(RuntimeError, match="render exploded"),
        ):
            handler.start_render({"frame": "5", "tile_action": "render"})

        mock_tile_rendering.restore_tile_render_state.assert_called_once()
        mock_tile_rendering.finalize_tile_render.assert_not_called()


class TestSetFrameChunkRange:
    """Tests that set_frame stores chunk range strings without casting to int"""

    def test_set_frame_single(self):
        handler = Cinema4DHandler(mock_map_path)
        handler.set_frame({"frame": "42"})
        assert handler.render_kwargs["frame"] == "42"

    def test_set_frame_range(self):
        handler = Cinema4DHandler(mock_map_path)
        handler.set_frame({"frame": "1-10"})
        assert handler.render_kwargs["frame"] == "1-10"


class TestPathmapBaseObject:
    """Tests for the _pathmap_base_object method"""

    @staticmethod
    def _create_mock_owner(owner_type=None, getitem_return=None, getitem_side_effect=None):
        """Helper to create a mock owner object with consistent setup"""
        mock_owner = Mock()
        mock_owner.GetType.return_value = owner_type or Mock()

        if getitem_side_effect:
            mock_owner.__getitem__ = Mock(side_effect=getitem_side_effect)
        else:
            mock_owner.__getitem__ = Mock(return_value=getitem_return)

        mock_owner.__setitem__ = Mock()
        return mock_owner

    @staticmethod
    def _create_mock_c4d(has_opyro=True, opyro_type=None):
        """Helper to create a mock c4d module with consistent constants"""
        mock_c4d = Mock()
        mock_c4d.REDSHIFT_LIGHT_PHYSICAL_TEXTURE = 1001
        mock_c4d.REDSHIFT_LIGHT_DOME_TEX0 = 1002
        mock_c4d.REDSHIFT_LIGHT_DOME_TEX1 = 1003
        mock_c4d.REDSHIFT_FILE_PATH = 2001
        mock_c4d.DTYPE_STRING = 3001
        mock_c4d.DescID = Mock(return_value=Mock())
        mock_c4d.DescLevel = Mock(return_value=Mock())

        if has_opyro:
            mock_c4d.Opyro = opyro_type or Mock()
        else:
            # Simulate older C4D versions without Opyro
            del mock_c4d.Opyro

        return mock_c4d

    def _run_pathmap_test(
        self, mock_owner, mock_c4d, mapped_path="/new/path/texture.jpg", expect_unmapped_pyro=False
    ):
        """Helper to run the pathmap test with given mocks"""
        handler = Cinema4DHandler(mock_map_path)

        with patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d", mock_c4d):
            result = handler._pathmap_base_object(mock_owner, mapped_path)

        assert handler.has_unmapped_pyro == expect_unmapped_pyro
        return result

    def _assert_setitem_calls_for_all_textures(self, mock_owner, mock_c4d, mapped_path):
        """Helper to assert __setitem__ is called correctly for all three texture types"""
        expected_calls: list[tuple[tuple[object, str], dict[str, object]]] = []
        desc_id = mock_c4d.DescID.return_value

        # Three texture types: PHYSICAL_TEXTURE, DOME_TEX0, DOME_TEX1
        assert mock_owner.__setitem__.call_count == 3

        # Create expected calls for all three texture types
        for _ in range(3):
            expected_calls.append(((desc_id, mapped_path), {}))

        assert mock_owner.__setitem__.call_args_list == expected_calls

    def test_pathmap_base_object_maps_redshift_light_textures(self):
        """Tests that _pathmap_base_object correctly maps Redshift light texture paths"""
        mock_owner = self._create_mock_owner(getitem_return="/old/path/texture.jpg")
        mock_c4d = self._create_mock_c4d(has_opyro=False)
        mapped_path = "/new/path/texture.jpg"

        result = self._run_pathmap_test(
            mock_owner, mock_c4d, mapped_path, expect_unmapped_pyro=False
        )

        assert result is True

        # Verify that __setitem__ is called with the correct desc_id and mapped_path for each texture type
        self._assert_setitem_calls_for_all_textures(mock_owner, mock_c4d, mapped_path)

    def test_pathmap_base_object_returns_false_when_no_textures(self):
        """Tests that _pathmap_base_object returns False when no textures are found"""
        mock_owner = self._create_mock_owner(getitem_return=None)
        mock_c4d = self._create_mock_c4d(has_opyro=False)

        result = self._run_pathmap_test(mock_owner, mock_c4d, expect_unmapped_pyro=False)

        assert result is False
        mock_owner.__setitem__.assert_not_called()

    def test_pathmap_base_object_handles_opyro_objects_in_c4d_2026_and_up(self):
        """Tests that _pathmap_base_object returns True for Opyro objects after processing Redshift textures"""
        mock_opyro_type = Mock()
        mock_owner = self._create_mock_owner(owner_type=mock_opyro_type, getitem_return=None)
        mock_c4d = self._create_mock_c4d(has_opyro=True, opyro_type=mock_opyro_type)

        result = self._run_pathmap_test(
            mock_owner, mock_c4d, "/new/path/pyro_output.exr", expect_unmapped_pyro=True
        )

        assert result is True
        mock_owner.__setitem__.assert_not_called()
        assert mock_owner.__getitem__.call_count == 3

    def test_pathmap_base_object_handles_opyro_objects_when_c4d_has_no_opyro_attribute(self):
        """Tests that _pathmap_base_object handles cases where c4d module doesn't have Opyro attribute (older versions)"""
        mock_owner = self._create_mock_owner(getitem_return="/old/path/texture.jpg")
        mock_c4d = self._create_mock_c4d(has_opyro=False)
        mapped_path = "/new/path/texture.jpg"

        result = self._run_pathmap_test(
            mock_owner, mock_c4d, mapped_path, expect_unmapped_pyro=False
        )

        assert result is True

        # Verify that __setitem__ is called with the correct desc_id and mapped_path for each texture type
        self._assert_setitem_calls_for_all_textures(mock_owner, mock_c4d, mapped_path)

    def test_pathmap_base_object_handles_non_opyro_objects_when_opyro_exists(self):
        """Tests that _pathmap_base_object correctly handles non-Opyro objects when Opyro class exists"""
        mock_opyro_type = Mock()
        mock_other_type = Mock()
        mock_owner = self._create_mock_owner(
            owner_type=mock_other_type, getitem_return="/old/path/texture.jpg"
        )
        mock_c4d = self._create_mock_c4d(has_opyro=True, opyro_type=mock_opyro_type)
        mapped_path = "/new/path/texture.jpg"

        result = self._run_pathmap_test(
            mock_owner, mock_c4d, mapped_path, expect_unmapped_pyro=False
        )

        assert result is True

        # Verify that __setitem__ is called with the correct desc_id and mapped_path for each texture type
        self._assert_setitem_calls_for_all_textures(mock_owner, mock_c4d, mapped_path)

    def test_pathmap_base_object_opyro_returns_true_regardless_of_redshift_result(self):
        """Tests that Opyro objects return True even if no Redshift textures were found"""
        mock_opyro_type = Mock()
        mock_owner = self._create_mock_owner(owner_type=mock_opyro_type, getitem_return=None)
        mock_c4d = self._create_mock_c4d(has_opyro=True, opyro_type=mock_opyro_type)

        result = self._run_pathmap_test(
            mock_owner, mock_c4d, "/new/path/pyro_output.exr", expect_unmapped_pyro=True
        )

        assert result is True
        mock_owner.__setitem__.assert_not_called()
        assert mock_owner.__getitem__.call_count == 3

    def test_pathmap_base_object_mixed_texture_presence(self):
        """Tests that _pathmap_base_object correctly handles when only some Redshift textures are present"""
        call_count = 0

        def mock_getitem_side_effect(desc_id):
            nonlocal call_count
            call_count += 1
            return "/old/path/physical_texture.jpg" if call_count == 1 else None

        mock_owner = self._create_mock_owner(getitem_side_effect=mock_getitem_side_effect)
        mock_c4d = self._create_mock_c4d(has_opyro=False)
        mapped_path = "/new/path/texture.jpg"

        result = self._run_pathmap_test(
            mock_owner, mock_c4d, mapped_path, expect_unmapped_pyro=False
        )

        assert result is True
        assert mock_owner.__setitem__.call_count == 1

        # Verify that __setitem__ is called only once with the correct desc_id and mapped_path
        # (only for the first texture type that has a path)
        desc_id = mock_c4d.DescID.return_value
        mock_owner.__setitem__.assert_called_once_with(desc_id, mapped_path)


class TestPathmapGraphView:
    """Tests for legacy Redshift GraphView node path mapping."""

    @staticmethod
    def _create_mock_c4d(gv_node_type):
        mock_c4d = Mock()
        mock_c4d.BaseShader = type("BaseShader", (), {})
        mock_c4d.BaseObject = type("BaseObject", (), {})
        mock_c4d.documents.BaseVideoPost = type("BaseVideoPost", (), {})
        mock_c4d.BaseMaterial = type("BaseMaterial", (), {})
        mock_c4d.modules.graphview.GvNode = gv_node_type
        mock_c4d.REDSHIFT_FILE_PATH = 2001
        mock_c4d.DTYPE_STRING = 3001
        mock_c4d.DescID = Mock(return_value=Mock())
        mock_c4d.DescLevel = Mock(return_value=Mock())
        return mock_c4d

    @staticmethod
    def _remap_single_gv_asset(handler, mock_c4d, owner, filename):
        def get_all_assets(_, **kwargs):
            kwargs["assetList"].append(
                {
                    "owner": owner,
                    "paramId": -1,
                    "filename": filename,
                    "nodeSpace": None,
                    "nodePath": None,
                }
            )

        handler.doc = Mock()
        mock_c4d.documents.GetAllAssetsNew.side_effect = get_all_assets
        with patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d", mock_c4d):
            handler._remap_assets()

    def test_pathmap_gv_node_maps_matching_relative_texture_path(self):
        class GvNode:
            def __init__(self, operator_container):
                self.operator_container = operator_container
                self.setitem = Mock()

            def GetOperatorContainer(self):
                return self.operator_container

            def __getitem__(self, key):
                return "albedo.jpg"

            def __setitem__(self, key, value):
                self.setitem(key, value)

        original_path = r"C:\source\tex\albedo.jpg"
        mapped_path = r"C:\Sessions\assetroot\tex\albedo.jpg"
        texture_parameter_id = 10000
        operator_container = MagicMock()
        operator_container.__len__.return_value = 1
        operator_container.GetIndexId.return_value = texture_parameter_id
        operator_container.GetType.return_value = 1036765
        owner = GvNode(operator_container)
        mock_c4d = self._create_mock_c4d(GvNode)

        handler = Cinema4DHandler(mock_map_path)
        with patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d", mock_c4d):
            result = handler._pathmap_gv_node(owner, original_path, mapped_path)

        assert result is True
        owner.setitem.assert_called_once_with(mock_c4d.DescID.return_value, mapped_path)

    def test_pathmap_gv_node_does_not_map_other_texture_data(self):
        class GvNode:
            def __init__(self, operator_container):
                self.operator_container = operator_container
                self.setitem = Mock()

            def GetOperatorContainer(self):
                return self.operator_container

            def __getitem__(self, key):
                return "roughness.jpg"

            def __setitem__(self, key, value):
                self.setitem(key, value)

        operator_container = MagicMock()
        operator_container.__len__.return_value = 1
        operator_container.GetIndexId.return_value = 10000
        operator_container.GetType.return_value = 1036765
        owner = GvNode(operator_container)
        mock_c4d = self._create_mock_c4d(GvNode)

        handler = Cinema4DHandler(mock_map_path)
        with patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d", mock_c4d):
            result = handler._pathmap_gv_node(
                owner, r"C:\source\tex\albedo.jpg", r"C:\Sessions\assetroot\tex\albedo.jpg"
            )

        assert result is False
        owner.setitem.assert_not_called()

    def test_pathmap_gv_node_does_not_map_ambiguous_texture_basenames(self):
        class GvNode:
            def __init__(self, operator_container):
                self.operator_container = operator_container
                self.setitem = Mock()

            def GetOperatorContainer(self):
                return self.operator_container

            def __getitem__(self, key):
                return "albedo.jpg"

            def __setitem__(self, key, value):
                self.setitem(key, value)

        operator_container = MagicMock()
        operator_container.__len__.return_value = 2
        operator_container.GetIndexId.side_effect = [10000, 10001]
        operator_container.GetType.return_value = 1036765
        owner = GvNode(operator_container)
        mock_c4d = self._create_mock_c4d(GvNode)

        handler = Cinema4DHandler(mock_map_path)
        with patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d", mock_c4d):
            result = handler._pathmap_gv_node(
                owner, r"C:\source\tex\albedo.jpg", r"C:\Sessions\assetroot\tex\albedo.jpg"
            )

        assert result is False
        owner.setitem.assert_not_called()

    def test_pathmap_gv_node_maps_all_parameters_with_an_identical_full_path(self):
        class GvNode:
            def __init__(self, operator_container, paths):
                self.operator_container = operator_container
                self.paths = paths
                self.setitem = Mock()

            def GetOperatorContainer(self):
                return self.operator_container

            def __getitem__(self, key):
                return self.paths[key]

            def __setitem__(self, key, value):
                self.setitem(key, value)

        original_path = r"C:\source\tex\albedo.jpg"
        mapped_path = r"C:\Sessions\assetroot\tex\albedo.jpg"
        operator_container = MagicMock()
        operator_container.__len__.return_value = 2
        operator_container.GetIndexId.side_effect = [10000, 10001]
        operator_container.GetType.return_value = 1036765
        first_desc_id = Mock()
        second_desc_id = Mock()
        mock_c4d = self._create_mock_c4d(GvNode)
        mock_c4d.DescID.side_effect = [first_desc_id, second_desc_id]
        owner = GvNode(
            operator_container,
            {first_desc_id: original_path, second_desc_id: original_path},
        )

        handler = Cinema4DHandler(mock_map_path)
        with patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d", mock_c4d):
            result = handler._pathmap_gv_node(owner, original_path, mapped_path)

        assert result is True
        owner.setitem.assert_has_calls(
            [call(first_desc_id, mapped_path), call(second_desc_id, mapped_path)]
        )

    def test_pathmap_gv_node_prefers_an_exact_path_over_ambiguous_basenames(self):
        class GvNode:
            def __init__(self, operator_container, paths):
                self.operator_container = operator_container
                self.paths = paths
                self.setitem = Mock()

            def GetOperatorContainer(self):
                return self.operator_container

            def __getitem__(self, key):
                return self.paths[key]

            def __setitem__(self, key, value):
                self.setitem(key, value)

        original_path = r"C:\source\wood\albedo.jpg"
        mapped_path = r"C:\Sessions\assetroot\wood\albedo.jpg"
        operator_container = MagicMock()
        operator_container.__len__.return_value = 2
        operator_container.GetIndexId.side_effect = [10000, 10001]
        operator_container.GetType.return_value = 1036765
        wood_desc_id = Mock()
        metal_desc_id = Mock()
        mock_c4d = self._create_mock_c4d(GvNode)
        mock_c4d.DescID.side_effect = [wood_desc_id, metal_desc_id]
        owner = GvNode(
            operator_container,
            {
                wood_desc_id: original_path,
                metal_desc_id: r"C:\source\metal\albedo.jpg",
            },
        )

        handler = Cinema4DHandler(mock_map_path)
        with patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d", mock_c4d):
            result = handler._pathmap_gv_node(owner, original_path, mapped_path)

        assert result is True
        owner.setitem.assert_called_once_with(wood_desc_id, mapped_path)

    def test_is_legacy_redshift_gv_node_handles_an_unavailable_graphview_type(self):
        mock_c4d = Mock()
        mock_c4d.modules.graphview = Mock(spec=[])
        handler = Cinema4DHandler(mock_map_path)

        with patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d", mock_c4d):
            result = handler._is_legacy_redshift_gv_node(Mock(), -1)

        assert result is False

    def test_remap_assets_does_not_write_param_minus_one_for_unmatched_gv_node(self):
        class GvNode:
            def __init__(self, operator_container):
                self.operator_container = operator_container
                self.setitem = Mock()

            def GetOperatorContainer(self):
                return self.operator_container

            def __getitem__(self, key):
                return "other.jpg"

            def __setitem__(self, key, value):
                self.setitem(key, value)

        operator_container = MagicMock()
        operator_container.__len__.return_value = 1
        operator_container.GetIndexId.return_value = 10000
        operator_container.GetType.return_value = 1036765
        owner = GvNode(operator_container)
        mock_c4d = self._create_mock_c4d(GvNode)
        handler = Cinema4DHandler(Mock(return_value=r"C:\Sessions\assetroot\tex\albedo.jpg"))

        self._remap_single_gv_asset(handler, mock_c4d, owner, r"C:\source\tex\albedo.jpg")

        owner.setitem.assert_not_called()

    def test_remap_assets_does_not_write_param_minus_one_when_gv_node_inspection_fails(self):
        class GvNode:
            def __init__(self):
                self.setitem = Mock()

            def GetOperatorContainer(self):
                raise RuntimeError("corrupt GraphView operator container")

            def __setitem__(self, key, value):
                self.setitem(key, value)

        owner = GvNode()
        mock_c4d = self._create_mock_c4d(GvNode)
        handler = Cinema4DHandler(Mock(return_value=r"C:\Sessions\assetroot\tex\albedo.jpg"))

        self._remap_single_gv_asset(handler, mock_c4d, owner, r"C:\source\tex\albedo.jpg")

        owner.setitem.assert_not_called()

    def test_pathmap_recognized_types_handles_gv_nodes(self):
        class GvNode:
            pass

        owner = GvNode()
        mock_c4d = self._create_mock_c4d(GvNode)
        handler = Cinema4DHandler(mock_map_path)

        with (
            patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d", mock_c4d),
            patch.object(handler, "_pathmap_gv_node", return_value=True) as mock_pathmap_gv_node,
        ):
            result = handler._pathmap_recognized_types(
                owner,
                -1,
                "tex/albedo.jpg",
                None,
                None,
                "C:/Sessions/assetroot/tex/albedo.jpg",
            )

        assert result is True
        mock_pathmap_gv_node.assert_called_once_with(
            owner, "tex/albedo.jpg", "C:/Sessions/assetroot/tex/albedo.jpg"
        )

    def test_pathmap_recognized_types_does_not_handle_gv_node_with_parameter_id(self):
        class GvNode:
            pass

        owner = GvNode()
        mock_c4d = self._create_mock_c4d(GvNode)
        handler = Cinema4DHandler(mock_map_path)

        with (
            patch("deadline.cinema4d_adaptor.Cinema4DClient.cinema4d_handler.c4d", mock_c4d),
            patch.object(handler, "_pathmap_gv_node") as mock_pathmap_gv_node,
        ):
            result = handler._pathmap_recognized_types(
                owner,
                10000,
                "tex/albedo.jpg",
                None,
                None,
                "C:/Sessions/assetroot/tex/albedo.jpg",
            )

        assert result is False
        mock_pathmap_gv_node.assert_not_called()
