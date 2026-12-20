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

from openpilot.cereal import log
import openpilot.cereal.messaging as messaging
from openpilot.common.api import Api, get_key_pair
from openpilot.common.params import Params
from openpilot.common.hardware.hw import Paths
from openpilot.common.swaglog import cloudlog
from openpilot.system.loggerd.uploader import listdir_by_creation
from openpilot.system.loggerd.xattr_cache import getxattr, setxattr

# Opt-in qlog upload to the ProMaster community server, separate from comma's uploader

NetworkType = log.DeviceState.NetworkType
COMMUNITY_HOST = os.getenv("COMMUNITY_HOST", "https://promaster.neggie.net").rstrip("/")
UPLOAD_ATTR_NAME = 'user.community_upload'
UPLOAD_ATTR_VALUE = b'1'
QLOG_NAME = "qlog.zst"
MAX_QLOG_SIZE = 25*1e6  # same limit as the stock uploader and the server
SEGMENT_RE = re.compile(r'^[0-9a-f]{8}--[0-9a-f]{10}--\d+$')

allow_sleep = bool(int(os.getenv("UPLOADER_SLEEP", "1")))
force_wifi = os.getenv("FORCEWIFI") is not None


def utc_now() -> datetime.datetime:
  return datetime.datetime.now(datetime.UTC).replace(tzinfo=None)


class CommunityUploader:
  def __init__(self, dongle_id: str, root: str, host: str | None = None):
    self.dongle_id = dongle_id
    self.api = Api(dongle_id)
    self.root = root
    self.host = host or COMMUNITY_HOST
    self.params = Params()

    _, _, public_key = get_key_pair()
    self.public_key_b64 = base64.b64encode(public_key.encode()).decode() if public_key else None

  def list_upload_files(self) -> Iterator[tuple[str, str]]:
    since = self.params.get("CommunityUploadSince")
    if since is None:
      return

    for logdir in listdir_by_creation(self.root):
      if not SEGMENT_RE.match(logdir):
        continue

      path = os.path.join(self.root, logdir)
      try:
        names = os.listdir(path)
        # the folder's mtime is when the segment closed (lock removed)
        finished = datetime.datetime.fromtimestamp(os.path.getmtime(path), datetime.UTC).replace(tzinfo=None)
      except OSError:
        continue

      if any(name.endswith(".lock") for name in names) or QLOG_NAME not in names:
        continue
      if finished < since:
        continue

      key = os.path.join(logdir, QLOG_NAME)
      fn = os.path.join(path, QLOG_NAME)
      try:
        if getxattr(fn, UPLOAD_ATTR_NAME) == UPLOAD_ATTR_VALUE:
          continue
      except OSError:
        # deleter could have deleted, so skip
        continue

      yield key, fn

  def do_upload(self, key: str, fn: str) -> requests.Response:
    if self.public_key_b64 is None:
      raise RuntimeError("public key is not configured")

    handle = self.params.get("CommunityHandle") or ""
    headers = {
      "Authorization": "JWT " + self.api.get_token(payload_extra={"handle": handle}),
      "X-Public-Key": self.public_key_b64,
      "Content-Type": "application/octet-stream",
    }
    with open(fn, "rb") as f:
      return requests.put(f"{self.host}/v1/upload/{key}", data=f, headers=headers, timeout=30)

  def upload(self, key: str, fn: str, network_type: int, metered: bool) -> bool:
    try:
      sz = os.path.getsize(fn)
    except OSError:
      cloudlog.exception("community_upload: getsize failed")
      return False

    if sz == 0 or sz > MAX_QLOG_SIZE:
      cloudlog.event("community_upload_skipped", key=key, fn=fn, sz=sz)
      success = True
    else:
      stat = None
      last_exc = None
      try:
        stat = self.do_upload(key, fn)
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
