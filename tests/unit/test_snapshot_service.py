"""
Comprehensive tests for snapshot service.

Tests cover:
- RTSP snapshot capture
- Batch snapshot updates
- Error handling and timeouts
- Threading and concurrency
"""
import pytest
import numpy as np
import threading
import time
from unittest.mock import MagicMock, patch

from app.models.camera import Camera
from app.models.snapshot import Snapshot
from app.services.snapshot_service import (
    MAX_WORKERS,
    get_camera_snapshot,
    process_camera,
    batch_update_snapshots,
    capture_snapshot
)


DAY = 24 * 60 * 60


@pytest.mark.unit
class TestGetCameraSnapshot:
    """Test get_camera_snapshot function."""

    def test_successful_capture(self, mock_cv2):
        """Test successful snapshot capture."""
        result = get_camera_snapshot("rtsp://test", timeout=10)

        assert result is not None
        assert isinstance(result, np.ndarray)
        assert result.shape == (480, 640, 3)

    def test_capture_with_timeout(self, mock_cv2):
        """Test capture with timeout."""
        # Mock read to return False (no frame)
        mock_cv2.return_value.read.return_value = (False, None)

        result = get_camera_snapshot("rtsp://test", timeout=1)

        assert result is None

    def test_capture_empty_url(self, mock_cv2):
        """Test capture with empty URL."""
        result = get_camera_snapshot("", timeout=10)

        assert result is None

    def test_capture_none_url(self, mock_cv2):
        """Test capture with None URL."""
        result = get_camera_snapshot(None, timeout=10)

        assert result is None

    def test_capture_connection_error(self):
        """Test handling of connection error."""
        with patch('cv2.VideoCapture') as mock_cap:
            mock_cap.side_effect = Exception("Connection failed")

            result = get_camera_snapshot("rtsp://test", timeout=10)

            assert result is None

    def test_capture_invalid_frame(self, mock_cv2):
        """Test handling invalid frame data."""
        # Mock returns success but empty frame
        mock_cv2.return_value.read.return_value = (True, np.array([]))

        result = get_camera_snapshot("rtsp://test", timeout=1)

        # Retries until the timeout
        assert result is None

    def test_capture_releases_camera(self, mock_cv2):
        """Test that camera is properly released."""
        get_camera_snapshot("rtsp://test", timeout=10)

        # Verify release was called
        mock_cv2.return_value.release.assert_called_once()

    def test_capture_with_custom_timeout(self, mock_cv2):
        """Test capture with custom timeout value."""
        mock_cv2.return_value.read.return_value = (False, None)

        start_time = time.time()
        result = get_camera_snapshot("rtsp://test", timeout=2)
        elapsed_time = time.time() - start_time

        assert result is None
        assert elapsed_time >= 2.0
        assert elapsed_time < 3.0  # Allow some overhead

    def test_capture_multiple_frames(self, mock_cv2):
        """Test capture returns first valid frame."""
        # First call fails, second succeeds
        mock_instance = mock_cv2.return_value
        mock_instance.read.side_effect = [
            (False, None),
            (True, np.zeros((480, 640, 3), dtype=np.uint8))
        ]

        result = get_camera_snapshot("rtsp://test", timeout=10)

        assert result is not None
        assert isinstance(result, np.ndarray)

    def test_capture_buffer_size_set(self, mock_cv2):
        """Test that capture buffer size is set."""
        get_camera_snapshot("rtsp://test", timeout=10)

        # Verify buffer size was set
        mock_cv2.return_value.set.assert_called()


def _add_snapshot(db_session, camera, age_seconds):
    db_session.add(Snapshot(
        camera_id=camera.id, image=b"old_data", width=1, height=1,
        capture_time=int(time.time()) - age_seconds,
    ))
    db_session.commit()


def _stored(db_session, camera):
    return db_session.query(Snapshot).filter_by(camera_id=camera.id).one_or_none()


@pytest.mark.unit
class TestProcessCamera:
    """Test process_camera function."""

    def test_creates_new_snapshot(self, db_session, sample_camera, mock_cv2, mock_time):
        """A camera without a snapshot gets one, stored as PNG."""
        result = process_camera(sample_camera, db_session, int(time.time()) - DAY)

        assert result["camera_id"] == sample_camera.id
        assert result["status"] == "created"
        stored = _stored(db_session, sample_camera)
        assert (stored.width, stored.height) == (640, 480)
        assert stored.image.startswith(b"\x89PNG")
        assert stored.capture_time == int(time.time())

    def test_recent_snapshot_is_skipped(self, db_session, sample_camera, mock_cv2, mock_time):
        """A snapshot newer than the cutoff is kept and the camera is not opened."""
        _add_snapshot(db_session, sample_camera, age_seconds=3600)

        result = process_camera(sample_camera, db_session, int(time.time()) - DAY)

        assert result["status"] == "skipped"
        assert _stored(db_session, sample_camera).image == b"old_data"
        mock_cv2.assert_not_called()

    def test_updates_old_snapshot(self, db_session, sample_camera, mock_cv2, mock_time):
        """A snapshot older than the cutoff is replaced."""
        _add_snapshot(db_session, sample_camera, age_seconds=100000)

        result = process_camera(sample_camera, db_session, int(time.time()) - DAY)

        assert result["status"] == "updated"
        stored = _stored(db_session, sample_camera)
        assert stored.image.startswith(b"\x89PNG")
        assert stored.capture_time == int(time.time())

    def test_capture_fails(self, db_session, sample_camera):
        """No frame: failed, nothing stored."""
        with patch('app.services.snapshot_service.get_camera_snapshot', return_value=None):
            result = process_camera(sample_camera, db_session, int(time.time()) - DAY)

        assert result["status"] == "failed"
        assert result["reason"] == "capture failed"
        assert _stored(db_session, sample_camera) is None

    def test_exception_is_reported_as_failed(self, db_session, sample_camera):
        """An unexpected error is reported, not raised."""
        with patch('app.services.snapshot_service.get_camera_snapshot', side_effect=Exception("Unexpected error")):
            result = process_camera(sample_camera, db_session, int(time.time()) - DAY)

        assert result["status"] == "failed"
        assert result["reason"] == "Unexpected error"


@pytest.mark.unit
class TestBatchUpdateSnapshots:
    """Test batch_update_snapshots function."""

    @staticmethod
    def _add_cameras(db_session, device, count):
        db_session.add_all([
            Camera(id=f"CAM_{i}", device_id=device.id, name=f"Camera {i}", rtsp_url=f"rtsp://{i}")
            for i in range(count)
        ])
        db_session.commit()

    def test_empty_database(self, db_session):
        """No cameras: every count is zero."""
        assert batch_update_snapshots(db_session) == {
            "checked": 0, "updated": 0, "created": 0, "failed": 0, "skipped": 0
        }

    def test_single_camera(self, db_session, sample_camera, mock_cv2):
        """One camera, through the real process_camera."""
        result = batch_update_snapshots(db_session)

        assert (result["checked"], result["created"], result["failed"]) == (1, 1, 0)
        assert _stored(db_session, sample_camera) is not None

    def test_every_camera_is_processed_and_counted(self, db_session, sample_device):
        """Each camera is processed once and counted under its own status."""
        self._add_cameras(db_session, sample_device, 10)
        statuses = {"CAM_0": "failed", "CAM_1": "updated", "CAM_2": "skipped"}

        with patch('app.services.snapshot_service.process_camera') as mock_process:
            mock_process.side_effect = lambda camera, db, cutoff: {"status": statuses.get(camera.id, "created")}
            result = batch_update_snapshots(db_session)

        assert mock_process.call_count == 10
        assert result == {"checked": 10, "updated": 1, "created": 7, "failed": 1, "skipped": 1}

    def test_camera_that_raises_counts_as_failed(self, db_session, sample_device):
        """One broken camera does not stop the others."""
        self._add_cameras(db_session, sample_device, 3)

        def process(camera, db, cutoff):
            if camera.id == "CAM_1":
                raise RuntimeError("broken")
            return {"status": "created"}

        with patch('app.services.snapshot_service.process_camera', side_effect=process):
            result = batch_update_snapshots(db_session)

        assert (result["created"], result["failed"]) == (2, 1)

    def test_cameras_run_in_parallel(self, db_session, sample_device):
        """MAX_WORKERS cameras are in progress at the same time."""
        self._add_cameras(db_session, sample_device, MAX_WORKERS)
        together = threading.Barrier(MAX_WORKERS, timeout=10)

        def process(camera, db, cutoff):
            together.wait()  # raises unless all of them get here at once
            return {"status": "created"}

        with patch('app.services.snapshot_service.process_camera', side_effect=process):
            result = batch_update_snapshots(db_session)

        assert result["created"] == MAX_WORKERS

    def test_stops_counting_at_the_time_limit(self, db_session, sample_device):
        """Past max_time no further results are collected."""
        self._add_cameras(db_session, sample_device, 5)

        with patch('app.services.snapshot_service.process_camera', return_value={"status": "created"}):
            result = batch_update_snapshots(db_session, max_time=-1)

        assert result["checked"] == 5
        assert result["created"] == 0


@pytest.mark.unit
class TestCaptureSnapshot:
    """Test capture_snapshot function."""

    def test_capture_snapshot_success(self, mock_cv2):
        """Test successful snapshot capture."""
        result = capture_snapshot("rtsp://test")

        assert result is not None
        assert isinstance(result, bytes)

    def test_capture_snapshot_invalid_url(self):
        """Test capture with invalid URL."""
        with pytest.raises(ValueError, match="Failed to capture"):
            capture_snapshot("")

    def test_capture_snapshot_encodes_to_jpeg(self, mock_cv2):
        """Test that snapshot is encoded as JPEG."""
        with patch('cv2.imencode') as mock_encode:
            mock_encode.return_value = (True, np.array([[1, 2, 3]], dtype=np.uint8))

            result = capture_snapshot("rtsp://test")

            # Verify imencode was called with JPEG format
            mock_encode.assert_called_once()
            args = mock_encode.call_args[0]
            assert args[0] == '.jpg'
            assert result == bytes([1, 2, 3])

    def test_capture_snapshot_encode_fails(self, mock_cv2):
        """Test handling when JPEG encoding fails."""
        with patch('cv2.imencode') as mock_encode:
            mock_encode.return_value = (False, None)

            with pytest.raises(ValueError):
                capture_snapshot("rtsp://test")

    def test_capture_snapshot_no_frame(self):
        """Test capture when no frame is available."""
        with patch('app.services.snapshot_service.get_camera_snapshot') as mock_get:
            mock_get.return_value = None

            with pytest.raises(ValueError):
                capture_snapshot("rtsp://test")


@pytest.mark.unit
class TestSnapshotServiceEdgeCases:
    """Test edge cases and error handling."""

    def test_second_run_updates_the_same_row(self, db_session, sample_camera, mock_cv2, mock_time):
        """Two forced runs leave one snapshot per camera."""
        cutoff_time = int(time.time()) + 1

        assert process_camera(sample_camera, db_session, cutoff_time)["status"] == "created"
        assert process_camera(sample_camera, db_session, cutoff_time)["status"] == "updated"
        assert db_session.query(Snapshot).count() == 1

    def test_invalid_image_data(self, db_session, sample_camera):
        """A frame that is not an image is reported as failed."""
        with patch('app.services.snapshot_service.get_camera_snapshot', return_value=np.array([1, 2, 3])):
            result = process_camera(sample_camera, db_session, int(time.time()) - DAY)

        assert result["status"] == "failed"
        assert _stored(db_session, sample_camera) is None

    def test_database_error_rolls_back(self, mock_db_session, mock_cv2):
        """A failed commit is rolled back and reported."""
        mock_db_session.query.return_value.filter.return_value.first.return_value = None
        mock_db_session.commit.side_effect = Exception("Commit failed")
        camera = Camera(id="CAM_1", device_id="DEV_1", name="Camera 1", rtsp_url="rtsp://1")

        result = process_camera(camera, mock_db_session, int(time.time()) - DAY)

        assert result["status"] == "failed"
        mock_db_session.rollback.assert_called_once()

    def test_memory_cleanup_on_error(self):
        """Test that resources are cleaned up on error."""
        with patch('cv2.VideoCapture') as mock_cap:
            mock_instance = MagicMock()
            mock_instance.read.side_effect = Exception("Read error")
            mock_cap.return_value = mock_instance

            result = get_camera_snapshot("rtsp://test", timeout=10)

            # Verify release was still called despite error
            mock_instance.release.assert_called_once()
