"""테스트 수집 시 서버 모듈의 초기화도 운영 DB에서 분리합니다."""
import os
import tempfile

_original_data_dir = os.environ.get("MAILSENDER_DATA_DIR")
_server_test_data = tempfile.TemporaryDirectory(prefix="mailsender-pytest-")
os.environ["MAILSENDER_DATA_DIR"] = _server_test_data.name


def pytest_unconfigure(config):
    _server_test_data.cleanup()
    if _original_data_dir is None:
        os.environ.pop("MAILSENDER_DATA_DIR", None)
    else:
        os.environ["MAILSENDER_DATA_DIR"] = _original_data_dir
