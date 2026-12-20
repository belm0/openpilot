#!/usr/bin/env python3
import base64
import datetime
import os
import random
import re
import threading
import time
import traceback
from collections.abc import Iterator

import requests
import zstandard as zstd

from openpilot.cereal import log
import openpilot.cereal.messaging as messaging
from openpilot.common.api import Api, get_key_pair
from openpilot.common.params import Params
from openpilot.common.hardware.hw import Paths
from openpilot.common.swaglog import cloudlog
from openpilot.system.loggerd.community_sanitize import sanitize_qlog, vehicle_id
from openpilot.system.loggerd.uploader import listdir_by_creation
from openpilot.system.loggerd.xattr_cache import getxattr, setxattr

# Opt-in qlog upload to the ProMaster community server, separate from comma's uploader

NetworkType = log.DeviceState.NetworkType
COMMUNITY_HOST = os.getenv("COMMUNITY_HOST", "https://promaster.neggie.net").rstrip("/")
UPLOAD_ATTR_NAME = 'user.community_upload'
UPLOAD_ATTR_VALUE = b'1'
QLOG_NAME = "qlog.zst"
MAX_QLOG_SIZE = 25*1e6  # same limit as the stock uploader and the server, applied to the sanitized qlog
SEGMENT_RE = re.compile(r'^[0-9a-f]{8}--[0-9a-f]{10}--\d+$')

allow_sleep = bool(int(os.getenv("UPLOADER_SLEEP", "1")))
force_wifi = os.getenv("FORCEWIFI") is not None


def utc_now() -> datetime.datetime:
  return datetime.datetime.now(datetime.UTC).replace(tzinfo=None)


def is_promaster_vin(vin: str) -> bool:
  # Ram (3C) with VIN positions 5-6 "RV" (ProMaster; the unsupported EV is "RW")
  return len(vin) == 17 and vin[:2] == "3C" and vin[4:6] == "RV"


def read_vin(fn: str) -> str | None:
  """carVin from the first carParams in a qlog, or None if it has none."""
  try:
    with open(fn, "rb") as f:
      dat = zstd.ZstdDecompressor().stream_reader(f).read()
    for evt in log.Event.read_multiple_bytes(dat):
      if evt.which() == "carParams":
        return str(evt.carParams.carVin)
  except Exception:
    cloudlog.exception("community_upload: failed to read carParams from %s", fn)
  return None


class CommunityUploader:
  def __init__(self, dongle_id: str, root: str, host: str | None = None):
    self.dongle_id = dongle_id
    self.api = Api(dongle_id)
    self.root = root
    self.host = host or COMMUNITY_HOST
    self.params = Params()
    # finished segments don't change, so their VIN is read once
    self.segment_vins: dict[str, str | None] = {}

    _, self.private_key, public_key = get_key_pair()
    self.public_key_b64 = base64.b64encode(public_key.encode()).decode() if public_key else None

  def segment_vin(self, logdir: str) -> str | None:
    if logdir not in self.segment_vins:
      self.segment_vins[logdir] = read_vin(os.path.join(self.root, logdir, QLOG_NAME))
    return self.segment_vins[logdir]

  def route_vin(self, logdir: str, finished: list[str]) -> str | None:
    # a segment can lack carParams (e.g. a route's short last segment), so fall back to the route's others
    vin = self.segment_vin(logdir)
    if vin is None:
      route = logdir.rsplit("--", 1)[0]
      for d in finished:
        if d != logdir and d.rsplit("--", 1)[0] == route:
          vin = self.segment_vin(d)
          if vin is not None:
            break
    return vin

  def list_upload_files(self) -> Iterator[tuple[str, str, str]]:
    """(key, path, route VIN) of each qlog to upload."""
    since = self.params.get("CommunityUploadSince")
    if since is None:
      return

    # finished segments, with the time each closed
    finished: dict[str, datetime.datetime] = {}
    for logdir in listdir_by_creation(self.root):
      if not SEGMENT_RE.match(logdir):
        continue

      path = os.path.join(self.root, logdir)
      try:
        names = os.listdir(path)
        # the folder's mtime is when the segment closed (lock removed)
        mtime = datetime.datetime.fromtimestamp(os.path.getmtime(path), datetime.UTC).replace(tzinfo=None)
      except OSError:
        continue

      if any(name.endswith(".lock") for name in names) or QLOG_NAME not in names:
        continue
      finished[logdir] = mtime

    finished_dirs = list(finished)
    for logdir, closed in finished.items():
      if closed < since:
        continue

      key = os.path.join(logdir, QLOG_NAME)
      fn = os.path.join(self.root, logdir, QLOG_NAME)
      try:
        if getxattr(fn, UPLOAD_ATTR_NAME) == UPLOAD_ATTR_VALUE:
          continue
      except OSError:
        # deleter could have deleted, so skip
        continue

      # only ProMaster routes, by VIN so unrecognized vans (MOCK) count too; undetected ones are checked again later
      vin = self.route_vin(logdir, finished_dirs)
      if vin is None or not is_promaster_vin(vin):
        continue

      yield key, fn, vin

  def do_upload(self, key: str, body: bytes, vin: str) -> requests.Response:
    if self.public_key_b64 is None or self.private_key is None:
      raise RuntimeError("device key is not configured")

    # the full VIN and private key stay on the device, only the derived ID is sent
    claims = {
      "handle": self.params.get("CommunityHandle") or "",
      "vehicle": vehicle_id(self.private_key, vin),
    }
    headers = {
      "Authorization": "JWT " + self.api.get_token(payload_extra=claims),
      "X-Public-Key": self.public_key_b64,
      "Content-Type": "application/octet-stream",
    }
    return requests.put(f"{self.host}/v1/upload/{key}", data=body, headers=headers, timeout=30)

  def upload(self, key: str, fn: str, vin: str, network_type: int, metered: bool) -> bool:
    try:
      with open(fn, "rb") as f:
        raw = f.read()
    except OSError:
      cloudlog.exception("community_upload: read failed")
      return False

    # only the sanitized qlog is ever sent
    try:
      body = sanitize_qlog(raw)
    except Exception:
      cloudlog.exception("community_upload: sanitize failed")
      body = None
    sz = len(body) if body is not None else 0

    if body is None or sz > MAX_QLOG_SIZE:
      cloudlog.event("community_upload_skipped", key=key, fn=fn, sz=sz, raw_sz=len(raw))
      success = True
    else:
      stat = None
      last_exc = None
      try:
        stat = self.do_upload(key, body, vin)
      except Exception as e:
        last_exc = (e, traceback.format_exc())

      if stat is not None and stat.status_code in (200, 201):
        cloudlog.event("community_upload_success", key=key, fn=fn, sz=sz, network_type=network_type, metered=metered)
        success = True
      elif stat is not None and stat.status_code in (400, 413):
        # bad path or size, retrying won't help
        cloudlog.event("community_upload_rejected", key=key, fn=fn, sz=sz, status_code=stat.status_code)
        success = True
      else:
        cloudlog.event("community_upload_failed", status_code=getattr(stat, "status_code", None), exc=last_exc,
                       key=key, fn=fn, sz=sz, network_type=network_type, metered=metered)
        success = False

    if success:
      try:
        setxattr(fn, UPLOAD_ATTR_NAME, UPLOAD_ATTR_VALUE)
      except OSError:
        cloudlog.event("community_uploader_setxattr_failed", key=key, fn=fn, sz=sz)

    return success

  def step(self, network_type: int, metered: bool) -> bool | None:
    d = next(self.list_upload_files(), None)
    if d is None:
      return None
    return self.upload(*d, network_type, metered)


def main(exit_event: threading.Event | None = None) -> None:
  if exit_event is None:
    exit_event = threading.Event()

  params = Params()
  dongle_id = params.get("DongleId")
  if dongle_id is None:
    cloudlog.info("community_uploader missing dongle_id")
    raise Exception("community_uploader can't start without dongle id")

  # opted in without the UI, start from now
  if params.get("CommunityUploadSince") is None:
    params.put("CommunityUploadSince", utc_now(), block=True)

  sm = messaging.SubMaster(['deviceState'])
  uploader = CommunityUploader(dongle_id, Paths.log_root())

  backoff = 0.1
  while not exit_event.is_set():
    sm.update(0)
    offroad = params.get_bool("IsOffroad")
    network_type = sm['deviceState'].networkType if not force_wifi else NetworkType.wifi
    if network_type == NetworkType.none:
      if allow_sleep:
        time.sleep(60 if offroad else 5)
      continue

    # uploads on metered connections too, qlogs are small
    success = uploader.step(sm['deviceState'].networkType.raw, sm['deviceState'].networkMetered)
    if success is None:
      backoff = 60 if offroad else 5
    elif success:
      backoff = 0.1
    else:
      cloudlog.info("community upload backoff %r", backoff)
      backoff = min(backoff*2, 120)
    if allow_sleep:
      time.sleep(backoff + random.uniform(0, backoff))


if __name__ == "__main__":
  main()
