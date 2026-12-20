import hashlib
import hmac

import capnp
import zstandard as zstd

from openpilot.cereal import log

# Everything that changes a qlog before it leaves the device for the ProMaster community server.
# The qlog on disk is never modified.

# location, road camera images and street names
DROPPED_SERVICES = ("gpsLocation", "gpsLocationExternal", "thumbnail", "navInstruction")

VEHICLE_ID_SALT = b"promaster-community-vin\0"


def blank_vin(vin: str) -> str:
  """Keep VIN positions 1-8, 10 and 11; hide the check digit (9) and serial (12-17). Unknown VINs are kept."""
  if len(vin) != 17 or vin == "0" * 17:
    return vin
  return vin[:8] + "*" + vin[9:11] + "*" * 6


def vehicle_id(private_key_pem: str, vin: str) -> str:
  """Stable per-device ID for a van. Needs the device's private key, so the server can't recover the VIN."""
  key = hashlib.sha256(VEHICLE_ID_SALT + private_key_pem.encode()).digest()
  return hmac.new(key, vin.encode(), hashlib.sha256).hexdigest()[:16]


def sanitize_qlog(raw: bytes) -> bytes | None:
  """Compressed qlog without DROPPED_SERVICES, device params or VIN serial. None if no events could be read."""
  # in chunks, so a corrupt file still gives the data before the error
  dat = bytearray()
  reader = zstd.ZstdDecompressor().stream_reader(raw)
  try:
    while chunk := reader.read(1 << 20):
      dat += chunk
  except zstd.ZstdError:
    pass

  out = []
  try:
    for evt in log.Event.read_multiple_bytes(dat):
      try:
        which = evt.which()
      except capnp.KjException:
        continue  # unknown type, can't tell what it holds
      if which in DROPPED_SERVICES:
        continue

      msg = evt.as_builder()
      if which == "initData":
        # all device params, including SSH keys and cached car params with the VIN
        msg.initData.init("params")
      elif which == "carParams":
        msg.carParams.carVin = blank_vin(msg.carParams.carVin)
      out.append(msg.to_bytes())
  except capnp.KjException:
    pass  # truncated or corrupt, keep the events read so far

  if not out:
    return None
  return zstd.compress(b"".join(out), 10)
