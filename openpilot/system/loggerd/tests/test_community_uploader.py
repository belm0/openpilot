import base64
import hashlib
import hmac
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import jwt
import zstandard as zstd
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from openpilot.cereal import log
import openpilot.cereal.messaging as messaging
from openpilot.common.params import Params
from openpilot.common.hardware.hw import Paths
from openpilot.common.test import OpenpilotTestCase
import openpilot.system.loggerd.community_uploader as community_uploader
from openpilot.system.loggerd.community_sanitize import DROPPED_SERVICES, blank_vin, sanitize_qlog
from openpilot.system.loggerd.community_uploader import CommunityUploader, UPLOAD_ATTR_NAME, UPLOAD_ATTR_VALUE
from openpilot.system.loggerd.uploader import UPLOAD_ATTR_NAME as COMMA_ATTR_NAME
from openpilot.system.loggerd.xattr_cache import getxattr, setxattr

DONGLE_ID = "0123456789abcdef"
SEG_FORMAT = "0000001e--2b67ae5805--{}"
OTHER_SEG_FORMAT = "0000001f--3c78bf6916--{}"


PROMASTER_VIN = "3C6MRVJG7RE123456"
OTHER_PROMASTER_VIN = "3C6LRVDG0PE654321"
PROMASTER_VIN_BLANKED = "3C6MRVJG*RE******"
OTHER_VIN = "3VWZZZAUZHM000000"
SECRET_PARAM = b"ssh-rsa SECRETKEY"
STREET = "Secret Street"
DROPPED = {"gpsLocation", "gpsLocationExternal", "thumbnail", "navInstruction"}


def make_events(vin: str | None) -> list[bytes]:
  init = messaging.new_message('initData')
  init.initData.gitBranch = "promaster"
  entries = init.initData.init('params').init('entries', 2)
  entries[0].key = "GithubSshKeys"
  entries[0].value = SECRET_PARAM
  entries[1].key = "CarVin"
  entries[1].value = (vin or "").encode()
  msgs = [init, messaging.new_message('deviceState')]

  if vin is not None:
    msg = messaging.new_message('carParams')
    msg.carParams.carFingerprint = "MOCK"
    msg.carParams.carVin = vin
    msgs.append(msg)

  gps = messaging.new_message('gpsLocation')
  gps.gpsLocation.latitude = 42.123456
  gps_ext = messaging.new_message('gpsLocationExternal')
  gps_ext.gpsLocationExternal.longitude = -71.654321
  thumbnail = messaging.new_message('thumbnail')
  thumbnail.thumbnail.thumbnail = b"\xff\xd8 road jpeg"
  nav = messaging.new_message('navInstruction')
  nav.navInstruction.maneuverPrimaryText = STREET
  msgs += [gps, gps_ext, thumbnail, nav, messaging.new_message('deviceState')]
  return [m.to_bytes() for m in msgs]


def make_qlog(vin: str | None) -> bytes:
  return zstd.compress(b"".join(make_events(vin)))


def read_events(body: bytes) -> list:
  dat = zstd.ZstdDecompressor().stream_reader(body).read()
  return list(log.Event.read_multiple_bytes(dat))


class FakeServer:
  def __init__(self):
    self.uploads: list[dict] = []
    self.status_code = 200
    self.condition = threading.Condition()

    server = self

    class Handler(BaseHTTPRequestHandler):
      def do_PUT(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        with server.condition:
          status_code = server.status_code
          if status_code == 200:
            server.uploads.append({"path": self.path, "headers": dict(self.headers), "body": body})
          server.condition.notify_all()
        self.send_response(status_code)
        self.send_header("Content-Length", "0")
        self.end_headers()

      def log_message(self, format, *args):  # noqa: A002
        pass

    self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    self.host = f"http://127.0.0.1:{self.httpd.server_address[1]}"
    self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
    self.thread.start()

  def wait_for_uploads(self, count: int):
    with self.condition:
      assert self.condition.wait_for(lambda: len(self.uploads) >= count, timeout=5), "Uploader did not upload all files"

  def stop(self):
    self.httpd.shutdown()
    self.httpd.server_close()


class TestCommunityUploader(OpenpilotTestCase):
  def setup_method(self):
    community_uploader.force_wifi = True
    community_uploader.allow_sleep = False

    # real device key so the token can be verified like the server does
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    self.public_pem = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    key_dir = Path(Paths.persist_root()) / "comma"
    key_dir.mkdir(parents=True, exist_ok=True)
    self.private_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                         serialization.NoEncryption())
    (key_dir / "id_rsa").write_bytes(self.private_pem)
    (key_dir / "id_rsa.pub").write_bytes(self.public_pem)

    self.params = Params()
    self.params.put("DongleId", DONGLE_ID, block=True)
    self.params.put("IsOffroad", True, block=True)
    self.params.put("CommunityHandle", "vanlife#1234", block=True)

    self.server = FakeServer()
    self.addCleanup(self.server.stop)
    self.enterContext(mock.patch.object(community_uploader, "COMMUNITY_HOST", self.server.host))

  def make_segment(self, num: int, lock: bool = False, comma_xattr: bytes | None = None, age: float | None = None,
                   vin: str | None = PROMASTER_VIN, seg_format: str = SEG_FORMAT, data: bytes | None = None) -> Path:
    seg_dir = Path(Paths.log_root()) / seg_format.format(num)
    seg_dir.mkdir(parents=True, exist_ok=True)
    qlog = seg_dir / "qlog.zst"
    qlog.write_bytes(make_qlog(vin) if data is None else data)
    (seg_dir / "rlog.zst").write_bytes(os.urandom(1000))
    if lock:
      (seg_dir / "rlog.lock").touch()
    if comma_xattr is not None:
      setxattr(str(qlog), COMMA_ATTR_NAME, comma_xattr)
    if age is not None:
      t = os.path.getmtime(seg_dir) - age
      os.utime(seg_dir, (t, t))
    return qlog

  def uploader(self) -> CommunityUploader:
    return CommunityUploader(DONGLE_ID, Paths.log_root())

  def expected_vehicle_id(self, vin: str) -> str:
    key = hashlib.sha256(b"promaster-community-vin\0" + self.private_pem).digest()
    return hmac.new(key, vin.encode(), hashlib.sha256).hexdigest()[:16]

  def check_sanitized(self, body: bytes) -> list:
    events = read_events(body)
    assert {e.which() for e in events}.isdisjoint(DROPPED)
    for e in events:
      if e.which() == "initData":
        assert len(e.initData.params.entries) == 0
        assert e.initData.gitBranch == "promaster"
      elif e.which() == "carParams":
        assert e.carParams.carVin == PROMASTER_VIN_BLANKED
    # nothing left anywhere in the raw bytes either
    dat = zstd.ZstdDecompressor().stream_reader(body).read()
    for secret in (PROMASTER_VIN.encode(), PROMASTER_VIN[11:].encode(), SECRET_PARAM, STREET.encode(), b"road jpeg"):
      assert secret not in dat
    return events

  def test_upload(self):
    qlogs = [self.make_segment(i) for i in (0, 1, 2, 10)]
    comma_marked = self.make_segment(11, comma_xattr=UPLOAD_ATTR_VALUE)
    originals = [q.read_bytes() for q in [*qlogs, comma_marked]]
    # not segments
    (Path(Paths.log_root()) / "boot").mkdir(parents=True)
    (Path(Paths.log_root()) / "boot" / "qlog.zst").write_bytes(b"boot")

    end_event = threading.Event()
    thread = threading.Thread(target=community_uploader.main, args=[end_event], daemon=True)
    thread.start()
    self.server.wait_for_uploads(5)
    end_event.set()
    thread.join()

    assert [u["path"] for u in self.server.uploads] == [f"/v1/upload/{SEG_FORMAT.format(i)}/qlog.zst" for i in (0, 1, 2, 10, 11)]
    for qlog, original, upload in zip([*qlogs, comma_marked], originals, self.server.uploads, strict=True):
      # sanitized copy is sent, the file on disk is untouched
      events = self.check_sanitized(upload["body"])
      assert [e.which() for e in events] == ["initData", "deviceState", "carParams", "deviceState"]
      assert qlog.read_bytes() == original
      assert getxattr(str(qlog), UPLOAD_ATTR_NAME) == UPLOAD_ATTR_VALUE

      assert base64.b64decode(upload["headers"]["X-Public-Key"]) == self.public_pem
      scheme, token = upload["headers"]["Authorization"].split(" ")
      assert scheme == "JWT"
      payload = jwt.decode(token, self.public_pem, algorithms=["RS256"])
      assert payload["identity"] == DONGLE_ID
      assert payload["handle"] == "vanlife#1234"
      assert payload["vehicle"] == self.expected_vehicle_id(PROMASTER_VIN)
      assert set(payload) == {"identity", "nbf", "iat", "exp", "handle", "vehicle"}

    # comma's upload marker is never touched
    for qlog in qlogs:
      assert getxattr(str(qlog), COMMA_ATTR_NAME) is None
    assert getxattr(str(comma_marked), COMMA_ATTR_NAME) == UPLOAD_ATTR_VALUE

  def test_no_upload_when_already_uploaded(self):
    qlog = self.make_segment(0)
    setxattr(str(qlog), UPLOAD_ATTR_NAME, UPLOAD_ATTR_VALUE)
    assert self.uploader().step(0, False) is None
    assert len(self.server.uploads) == 0

  def test_no_upload_with_lock_file(self):
    self.make_segment(0, lock=True)
    assert list(self.uploader().list_upload_files()) == []
    assert self.uploader().step(0, False) is None
    assert len(self.server.uploads) == 0

  def test_drives_already_on_device_uploaded(self):
    old = self.make_segment(0, age=7 * 24 * 60 * 60)
    new = self.make_segment(1)
    up = self.uploader()
    assert [fn for _, fn, _ in up.list_upload_files()] == [str(old), str(new)]

  def test_is_promaster_vin(self):
    assert community_uploader.is_promaster_vin(PROMASTER_VIN)
    assert community_uploader.is_promaster_vin("3C7WRVLG0NE000000")  # cutaway
    assert not community_uploader.is_promaster_vin("3C6MRWEG0TE000000")  # EV, not supported
    assert not community_uploader.is_promaster_vin(OTHER_VIN)
    assert not community_uploader.is_promaster_vin("0" * 17)
    assert not community_uploader.is_promaster_vin("")

  def test_only_promaster_routes(self):
    # carFingerprint is MOCK in these qlogs: unrecognized ProMasters still count
    promaster = self.make_segment(0)
    # no carParams in this segment, but its route is a ProMaster
    promaster_last = self.make_segment(1, vin=None)
    self.make_segment(0, vin=OTHER_VIN, seg_format=OTHER_SEG_FORMAT)
    self.make_segment(1, vin=None, seg_format=OTHER_SEG_FORMAT)
    up = self.uploader()
    assert [(fn, vin) for _, fn, vin in up.list_upload_files()] == [(str(promaster), PROMASTER_VIN), (str(promaster_last), PROMASTER_VIN)]

  def test_unknown_vin_skipped(self):
    self.make_segment(0, vin="0" * 17)
    assert list(self.uploader().list_upload_files()) == []

  def test_undetected_route_checked_later(self):
    qlog = self.make_segment(1, vin=None)
    up = self.uploader()
    assert list(up.list_upload_files()) == []
    # carParams shows up once another segment of the route finishes
    self.make_segment(0)
    assert str(qlog) in [fn for _, fn, _ in up.list_upload_files()]

  def test_in_progress_segment_not_read(self):
    self.make_segment(0, lock=True)
    self.make_segment(1, vin=None)
    up = self.uploader()
    assert list(up.list_upload_files()) == []
    assert SEG_FORMAT.format(0) not in up.segment_vins

  def test_handle_change(self):
    self.make_segment(0)
    self.make_segment(1)
    up = self.uploader()
    assert up.step(0, False)
    self.params.put("CommunityHandle", "newname", block=True)
    assert up.step(0, False)

    handles = [jwt.decode(u["headers"]["Authorization"].split(" ")[1], self.public_pem, algorithms=["RS256"])["handle"]
               for u in self.server.uploads]
    assert handles == ["vanlife#1234", "newname"]

  def test_token_reused(self):
    for i in range(2):
      self.make_segment(i)
    for i in range(2):
      self.make_segment(i, vin=OTHER_PROMASTER_VIN, seg_format=OTHER_SEG_FORMAT)
    up = self.uploader()
    with mock.patch.object(up.api, "get_token", wraps=up.api.get_token) as get_token, \
         mock.patch.object(community_uploader.time, "monotonic", return_value=1000.0) as monotonic:
      assert up.step(0, False) and up.step(0, False)
      assert get_token.call_count == 1
      # a new vehicle gets its own token
      assert up.step(0, False)
      assert get_token.call_count == 2
      # signed again once the token is old
      monotonic.return_value = 1000.0 + community_uploader.TOKEN_REUSE_S + 1
      assert up.step(0, False)
      assert get_token.call_count == 3

    tokens = [u["headers"]["Authorization"] for u in self.server.uploads]
    assert tokens[0] == tokens[1] != tokens[2]
    for token in tokens:
      jwt.decode(token.split(" ")[1], self.public_pem, algorithms=["RS256"])

  def test_failed_upload_not_marked(self):
    for status_code in (401, 500):
      self.server.status_code = status_code
      qlog = self.make_segment(0)
      assert self.uploader().step(0, False) is False
      assert getxattr(str(qlog), UPLOAD_ATTR_NAME) is None

  def test_rejected_upload_marked(self):
    self.server.status_code = 400
    qlog = self.make_segment(0)
    assert self.uploader().step(0, False) is True
    assert getxattr(str(qlog), UPLOAD_ATTR_NAME) == UPLOAD_ATTR_VALUE

  def test_dropped_services(self):
    assert set(DROPPED_SERVICES) == DROPPED

  def test_blank_vin(self):
    assert blank_vin("3C6MRVJG3RE104123") == "3C6MRVJG*RE******"
    assert blank_vin(PROMASTER_VIN) == PROMASTER_VIN_BLANKED
    assert blank_vin("0" * 17) == "0" * 17
    assert blank_vin("") == ""

  def test_vin_can_frames_removed(self):
    vin = PROMASTER_VIN.encode()
    can = messaging.new_message('can', 5)
    frames = [(0x416, 0, b"\x00" + vin[0:7]), (0x416, 2, b"\x02" + vin[14:17]),  # broadcast, incl. the short last frame
              (0x18DAF130, 0, b"\x21" + vin[10:17]),  # UDS 22 F190 response piece
              (0x7E8, 1, b"\x21" + vin[3:10]),  # OBD 09 02 response piece
              (0x2E2, 0, b"\x01\x02\x03\x04")]  # anything else stays
    for dst, (addr, src, dat) in zip(can.can, frames, strict=True):
      dst.address, dst.src, dst.dat = addr, src, dat
    sendcan = messaging.new_message('sendcan', 1)
    sendcan.sendcan[0].address, sendcan.sendcan[0].dat = 0x18DA30F1, b"\x03\x22\xf1\x90"  # the request has no VIN
    body = sanitize_qlog(zstd.compress(b"".join(make_events(PROMASTER_VIN) + [can.to_bytes(), sendcan.to_bytes()])))
    assert body is not None
    events = read_events(body)

    [kept] = [e.can for e in events if e.which() == "can"]
    assert [(f.address, f.src, f.dat) for f in kept] == [(0x2E2, 0, b"\x01\x02\x03\x04")]
    [sent] = [e.sendcan for e in events if e.which() == "sendcan"]
    assert [f.address for f in sent] == [0x18DA30F1]
    dat = zstd.ZstdDecompressor().stream_reader(body).read()
    for piece in (vin[11:], vin[14:17], vin[10:17], vin[3:10]):
      assert piece not in dat

  def test_sanitize_unknown_vin_unchanged(self):
    body = sanitize_qlog(make_qlog("0" * 17))
    assert body is not None
    events = read_events(body)
    assert [e.carParams.carVin for e in events if e.which() == "carParams"] == ["0" * 17]

  def test_truncated_qlog(self):
    # loggerd stopped mid-event: the events before it are sanitized and sent
    events = make_events(PROMASTER_VIN)
    dat = b"".join(events[:-1]) + events[-1][:len(events[-1]) // 2]
    qlog = self.make_segment(0, data=zstd.compress(dat))
    original = qlog.read_bytes()
    assert self.uploader().step(0, False) is True
    assert len(self.server.uploads) == 1
    events = self.check_sanitized(self.server.uploads[0]["body"])
    assert [e.which() for e in events] == ["initData", "deviceState", "carParams"]
    assert qlog.read_bytes() == original

  def test_unusable_qlog_not_uploaded(self):
    # the route's VIN comes from segment 0, the others can't be read
    self.make_segment(0)
    bad = [self.make_segment(i, data=data) for i, data in
           enumerate((b"", os.urandom(1000), make_qlog(PROMASTER_VIN)[:20]), start=1)]
    up = self.uploader()
    for _ in range(4):
      assert up.step(0, False) is True
    assert up.step(0, False) is None
    assert [u["path"] for u in self.server.uploads] == [f"/v1/upload/{SEG_FORMAT.format(0)}/qlog.zst"]
    for qlog in bad:
      assert getxattr(str(qlog), UPLOAD_ATTR_NAME) == UPLOAD_ATTR_VALUE

  def test_size_limit_on_sanitized(self):
    qlog = self.make_segment(0)
    body = sanitize_qlog(qlog.read_bytes())
    assert body is not None
    with mock.patch.object(community_uploader, "MAX_QLOG_SIZE", len(body) - 1):
      assert self.uploader().step(0, False) is True
    assert len(self.server.uploads) == 0
    assert getxattr(str(qlog), UPLOAD_ATTR_NAME) == UPLOAD_ATTR_VALUE
