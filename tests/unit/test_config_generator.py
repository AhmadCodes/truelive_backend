"""
Comprehensive tests for configuration generator service.

Tests cover:
- Device configuration generation
- RTSP password encoding
- OSD color assignment
- LocationUris building
- Edge cases and error handling
"""
import uuid

import pytest

from app.models.camera import Camera
from app.models.category import SiteCategory, SiteCategoryMapping
from app.models.device import Device
from app.models.screen import Screen
from app.models.site import Site
from app.models.site_camera_layout import SiteCamerasLayout
from app.models.view import View
from app.services.config_generator import (
    generate_config,
    _get_site_color,
    _get_location_uris,
    _create_empty_source
)


def _slot(camera="CAM_1", **overrides):
    """A slot as config_loader emits it: "site_*" carries the device."""
    slot = {
        "site_id": "DEV_1",
        "site_name": "Device 1",
        "camera_id": camera,
        "camera_name": f"Name of {camera}",
        "rtsp_url": f"rtsp://{camera}",
        "use_tcp": False,
    }
    slot.update(overrides)
    return slot


def _config(screens):
    """Loader output for PC pc_1; screens: {screen id: (rows, columns, views)}."""
    return {
        "pcs": {"pc_1": {
            "name": "PC 1",
            "screen_layout_id": "lay_1",
            "screens": {
                screen_id: {
                    "name": screen_id,
                    "layout": {"rows": rows, "columns": columns},
                    "switching_interval": 10,
                }
                for screen_id, (rows, columns, _) in screens.items()
            },
        }},
        "mappings": {"screen_to_cameras": {
            "pc_1": {screen_id: views for screen_id, (_, _, views) in screens.items()}
        }},
    }


@pytest.fixture
def wall(db_session):
    """A site with one device, and a 2x2 screen with two views."""
    db_session.add_all([
        Site(id="SITE_1", name="Site 1"),
        Device(id="DEV_1", site_id="SITE_1", name="Device 1", nvr_username="admin", nvr_password="pass"),
        Screen(id="s1", screen_layout_id="lay_1", name="Monitor 1", rows=2, columns=2, switching_interval=10),
        # The ids sort against view_number: the rotation must follow view_number.
        View(id="v_b", screen_id="s1", name="First", layout_rows=2, layout_columns=2, view_number=1),
        View(id="v_a", screen_id="s1", name="Second", layout_rows=2, layout_columns=2, view_number=2),
    ])
    db_session.commit()
    return db_session


@pytest.mark.unit
class TestGenerateConfig:
    """Test generate_config function."""

    def test_generate_empty_config(self, mock_db_session):
        """Test generating config from empty input."""
        site_config = {"pcs": {}, "mappings": {"screen_to_cameras": {}}}

        result = generate_config(site_config, mock_db_session)

        assert result["width"] == 640
        assert result["height"] == 480
        assert result["screens"] == []

    def test_screen_header(self, wall):
        """The PC and screen fields a station reads."""
        result = generate_config(_config({"s1": (2, 2, {"v_b": {"slot_1_1": _slot()}})}), wall)

        assert (result["pc_id"], result["pc_name"]) == ("pc_1", "PC 1")
        screen, = result["screens"]
        assert screen["id"] == "pcpc_1_layoutlay_1_screens1"
        assert screen["display_idx"] == 0
        assert screen["switchInterval"] == 10
        assert screen["title"] == "Monitor 1"

    def test_source_entry(self, wall):
        """A filled slot names the real site, the device and the camera."""
        result = generate_config(_config({"s1": (2, 2, {"v_b": {"slot_1_2": _slot()}})}), wall)

        groups = result["screens"][0]["source_groups"]
        assert len(groups) == 4  # one per slot
        source, = groups[1]
        assert source["id"] == "SITE_1_DEV_1_CAM_1"
        assert (source["site_id"], source["site_name"]) == ("SITE_1", "Site 1")
        assert (source["device_id"], source["device_name"]) == ("DEV_1", "Device 1")
        assert source["osd_text"] == "Site 1 - Device 1 - Name of CAM_1"
        assert source["url"] == "rtsp://CAM_1"
        assert (source["pos_x"], source["pos_y"]) == (1, 0)
        assert (source["view_id"], source["view_name"]) == ("v_b", "First")
        assert source["use_tcp"] is False

    def test_use_tcp_true_propagates_to_source_entry(self, wall):
        """use_tcp=True in slot_data must surface as use_tcp: True in the generated source entry."""
        result = generate_config(_config({"s1": (2, 2, {"v_b": {"slot_1_1": _slot(use_tcp=True)}})}), wall)

        assert result["screens"][0]["source_groups"][0][0]["use_tcp"] is True

    def test_password_encoding_in_config(self, wall):
        """Test that RTSP passwords are URL-encoded."""
        slot = _slot(rtsp_url="rtsp://admin:p@ss@192.168.1.100:554/stream")
        result = generate_config(_config({"s1": (2, 2, {"v_b": {"slot_1_1": slot}})}), wall)

        source = result["screens"][0]["source_groups"][0][0]
        assert source["url"] == "rtsp://admin:p%40ss@192.168.1.100:554/stream"

    def test_views_rotate_in_view_number_order(self, wall):
        """Each slot lists one source per view, ordered by view_number."""
        views = {"v_a": {"slot_1_1": _slot("CAM_2")}, "v_b": {"slot_1_1": _slot("CAM_1")}}
        result = generate_config(_config({"s1": (2, 2, views)}), wall)

        first_slot = result["screens"][0]["source_groups"][0]
        assert [(s["view_n"], s["camera_id"]) for s in first_slot] == [(0, "CAM_1"), (1, "CAM_2")]

    def test_empty_slots_keep_views_aligned(self, wall):
        """A view without a camera in a slot gets a blank entry there."""
        views = {"v_b": {"slot_1_1": _slot("CAM_1")}, "v_a": {"slot_2_2": _slot("CAM_2")}}
        result = generate_config(_config({"s1": (2, 2, views)}), wall)

        groups = result["screens"][0]["source_groups"]
        assert [[s["camera_id"] for s in group] for group in groups] == [
            ["CAM_1", ""], ["", ""], ["", ""], ["", "CAM_2"],
        ]
        assert groups[0][1]["url"] == ""

    def test_views_and_screens_without_cameras_are_omitted(self, wall):
        """An empty view is dropped; a screen with only empty views too."""
        views = {"v_b": {"slot_1_1": _slot()}, "v_a": {}}
        result = generate_config(_config({"empty": (2, 2, {"v": {}}), "s1": (2, 2, views)}), wall)

        screen, = result["screens"]
        assert screen["title"] == "Monitor 1"
        assert screen["display_idx"] == 0
        assert len(screen["source_groups"][0]) == 1


@pytest.mark.unit
class TestGetSiteColor:
    """Test _get_site_color function."""

    def test_get_color_for_site_with_category(self, db_session):
        """Test getting color for site with category."""
        site = Site(id="SITE_1", name="Site 1")
        category_id = uuid.uuid4()
        category = SiteCategory(id=category_id, name="Category 1", color=0xFF0000FF)  # Red
        mapping = SiteCategoryMapping(site_id="SITE_1", category_id=category_id)

        db_session.add_all([site, category, mapping])
        db_session.commit()

        color = _get_site_color("SITE_1", db_session)

        assert color == "0xFF0000FF"

    def test_get_default_color_no_category(self, db_session):
        """Test default color when site has no category."""
        site = Site(id="SITE_1", name="Site 1")
        db_session.add(site)
        db_session.commit()

        color = _get_site_color("SITE_1", db_session)

        assert color == "0xFFFFFFFF"  # White default

    def test_get_color_nonexistent_site(self, db_session):
        """Test getting color for non-existent site."""
        color = _get_site_color("NONEXISTENT", db_session)

        assert color == "0xFFFFFFFF"  # Default white

    def test_get_color_database_error(self, mock_db_session):
        """Test error handling when database query fails."""
        mock_db_session.query.side_effect = Exception("Database error")

        color = _get_site_color("SITE_1", mock_db_session)

        assert color == "0xFFFFFFFF"  # Default on error


@pytest.mark.unit
class TestGetLocationUris:
    """Test _get_location_uris function."""

    def test_get_uris_for_site(self, db_session):
        """Test getting location URIs for a site."""
        site = Site(id="SITE_1", name="Site 1")
        cam1 = Camera(id="CAM_1", device_id="DEV_1", name="Camera 1", rtsp_url="rtsp://1")
        cam2 = Camera(id="CAM_2", device_id="DEV_1", name="Camera 2", rtsp_url="rtsp://2")

        layout1 = SiteCamerasLayout(site_id="SITE_1", site_name="Site 1", slot_row=1, slot_col=1, camera_id="CAM_1")
        layout2 = SiteCamerasLayout(site_id="SITE_1", site_name="Site 1", slot_row=1, slot_col=2, camera_id="CAM_2")

        db_session.add_all([site, cam1, cam2, layout1, layout2])
        db_session.commit()

        uris = _get_location_uris("SITE_1", db_session)

        assert uris == [
            {"url": "rtsp://1", "osd_text": "Camera 1"},
            {"url": "rtsp://2", "osd_text": "Camera 2"},
        ]

    def test_get_uris_empty_layout(self, db_session):
        """Test getting URIs when site has no layout."""
        site = Site(id="SITE_1", name="Site 1")
        db_session.add(site)
        db_session.commit()

        uris = _get_location_uris("SITE_1", db_session)

        assert uris == []

    def test_get_uris_nonexistent_site(self, db_session):
        """Test getting URIs for non-existent site."""
        uris = _get_location_uris("NONEXISTENT", db_session)

        assert uris == []

    def test_get_uris_with_null_camera(self, db_session):
        """Test handling when camera is deleted but layout remains."""
        site = Site(id="SITE_1", name="Site 1")
        layout = SiteCamerasLayout(site_id="SITE_1", site_name="Site 1", slot_row=1, slot_col=1, camera_id="NONEXISTENT_CAM")

        db_session.add_all([site, layout])
        db_session.commit()

        uris = _get_location_uris("SITE_1", db_session)

        # Should skip cameras that don't exist
        assert uris == []

    def test_get_uris_database_error(self, mock_db_session):
        """Test error handling when database query fails."""
        mock_db_session.query.side_effect = Exception("Database error")

        uris = _get_location_uris("SITE_1", mock_db_session)

        assert uris == []


@pytest.mark.unit
class TestCreateEmptySource:
    """Test _create_empty_source function."""

    def test_create_empty_source_basic(self):
        """Test creating basic empty source."""
        source = _create_empty_source()

        assert "id" in source
        assert "url" in source
        assert source["url"] == ""
        assert source["use_tcp"] is False

    def test_empty_source_structure(self):
        """Test empty source has correct structure."""
        source = _create_empty_source()

        # Check all required fields
        required_fields = ["id", "osd_text", "url", "osd_color", "LocationUris", "use_tcp"]
        for field in required_fields:
            assert field in source

    def test_empty_source_values(self):
        """Test empty source has correct default values."""
        source = _create_empty_source()

        assert source["osd_text"] == ""
        assert source["osd_color"] == "0xFFFFFFFF"
        assert source["LocationUris"] == []
        assert source["use_tcp"] is False


@pytest.mark.unit
class TestConfigGeneratorEdgeCases:
    """Test edge cases and error handling."""

    def test_unknown_device_has_blank_site(self, wall):
        """A device missing from the database still yields its camera."""
        slot = _slot(site_id="GONE", site_name="Gone")
        result = generate_config(_config({"s1": (2, 2, {"v_b": {"slot_1_1": slot}})}), wall)

        source = result["screens"][0]["source_groups"][0][0]
        assert (source["site_id"], source["device_id"], source["url"]) == ("", "GONE", "rtsp://CAM_1")
        assert source["LocationUris"] == []

    def test_config_with_very_large_grid(self, wall):
        """Every slot of a 10x10 grid is emitted, the last one included."""
        result = generate_config(_config({"s1": (10, 10, {"v_b": {"slot_10_10": _slot()}})}), wall)

        groups = result["screens"][0]["source_groups"]
        assert len(groups) == 100
        assert groups[99][0]["camera_id"] == "CAM_1"

    def test_config_with_multiple_screens(self, wall):
        """Screens keep their order and are numbered for the displays."""
        view = {"v": {"slot_1_1": _slot()}}
        result = generate_config(_config({"s1": (2, 2, view), "s2": (3, 3, view)}), wall)

        assert [(s["display_idx"], len(s["source_groups"])) for s in result["screens"]] == [(0, 4), (1, 9)]
