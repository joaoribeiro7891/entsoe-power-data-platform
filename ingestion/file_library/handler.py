import requests, os, logging, re, time, csv, io, json
from collections import Counter
from datetime import datetime, time as clock, timedelta, timezone
from zoneinfo import ZoneInfo
import boto3
from botocore.exceptions import ClientError
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


TOKEN_URL = "https://keycloak.tp.entsoe.eu/realms/tp/protocol/openid-connect/token"
CLIENT_ID = "tp-fms-public"
TIMEOUT_SECONDS = 30
LIST_URL = "https://fms.tp.entsoe.eu/listFileMetadata"
TOP_LEVEL_FOLDER = "TP_export"

DATASET_FOLDERS = [
    "ActualTotalLoad_6.1.A_r3",                                         # Actual Total Load
    "AggregatedGenerationPerType_16.1.B_C_r3",                          # Generation Per Type
    "ActualGenerationOutputPerGenerationUnit_16.1.A_r3",                # Generation Per Unit
    "EnergyPrices_12.1.D_r3.1",                                         # Day-Ahead Energy Prices
    "PhysicalFlows_12.1.G_r3",                                          # Physical Flows
    "GenerationForecastsForWindAndSolar_14.1.D_r3",                     # Generation Forecasts for Wind and Solar
    "InstalledGenerationCapacityAggregated_14.1.A_r3",                  # Installed Generation Capacity
    "UnavailabilityOfProductionAndGenerationUnits_15.1.A_B_C_D_r3.1",   # Unavailability of Production and Generation Units
    "ImbalancePrices_17.1.G_r3.1",                                      # Imbalance Prices (collected from 2026-12-18)
]

# ENTSO-E's own history of each value (Initial, Gate Closure and Latest). Only loaded through the backfill mode, not by the
# daily run: the files are large, and the daily versions of the datasets above already hold the steps in between.
VALUE_HISTORY_TOP_LEVEL_FOLDER = "TP_value_history"
VALUE_HISTORY_FOLDERS = [
    "ActualTotalLoad_6.1.A_ValueHistory_r3",                            # Actual Total Load
    "AggregatedGenerationPerType_16.1.B_C_ValueHistory_r3",             # Generation Per Type
]

# Forecasts collected at 11:15 Brussels time, before the day-ahead auction closes at 12:00: what a participant knew when bidding.
# The value is the column that must be filled in for tomorrow.
PRE_AUCTION_FOLDERS = {
    "DayAheadTotalLoadForecast_6.1.B_r3": "TotalLoad[MW]",                                      # Day-ahead Total Load Forecast
    "GenerationForecastsForWindAndSolar_14.1.D_r3": "DayAheadGenerationForecast[MW]",           # Day-ahead Generation Forecasts for Wind and Solar
}
EXPORT_LOG = "Export_log_r3.csv"    # in the top-level folder: when ENTSO-E last exported each file
MARKET_TIMEZONE = "Europe/Brussels"

MAX_IDS_PER_DOWNLOAD = 100  # File Library API limit (https://transparencyplatform.zendesk.com/hc/en-us/articles/35960137882129-File-Library-Guide)
DOWNLOAD_URL = "https://fms.tp.entsoe.eu/downloadFileContent"

s3 = boto3.client("s3")
ssm = boto3.client("ssm")
SSM_USERNAME = "/entsoe/username"
SSM_PASSWORD = "/entsoe/password"   # SecureString: stored encrypted
WATERMARK_KEY = "state/file_library/watermark.txt"
INITIAL_WATERMARK = "2026-10-31T00:00:00.000Z"  # first run only: a week before the start (2026-11-07) so it also picks up the installed capacity file, last updated 2026-11-01
MAX_WINDOW_DAYS = 30  # the list API rejects updatedAt windows over 31 days (since 2026-11-20); longer windows are split

# Retry strategy for temporary failures with exponential backoff
http = requests.Session()
http.mount("https://", HTTPAdapter(max_retries=Retry(
  total=3,
  backoff_factor=2,
  status_forcelist=[429, 500, 502, 503, 504],
  allowed_methods=["POST"],
  raise_on_status=False
))) 


def get_token(username: str, password: str) -> str:
  
  """
  Fetches an OAuth access token for the ENTSO-E File Library.
  Args:
    username (str): The ENTSO-E username.
    password (str): The ENTSO-E password.

  Returns:
    str: The access token.

  Raises:
    requests.HTTPError: If Keycloak rejects the request
  """

  response = http.post(TOKEN_URL, data={
      "client_id": CLIENT_ID,
      "grant_type": "password",
      "username": username,
      "password": password
  }, timeout=TIMEOUT_SECONDS)
  response.raise_for_status()

  return response.json()["access_token"]




def top_level_folder(folder: str) -> str:
  """
  Returns the top-level folder that holds a dataset folder.

  Args:
    folder: The dataset folder, e.g. "ActualTotalLoad_6.1.A_r3".

  Returns:
    "TP_value_history" for the value history datasets, "TP_export" for all others.
  """

  return VALUE_HISTORY_TOP_LEVEL_FOLDER if folder in VALUE_HISTORY_FOLDERS else TOP_LEVEL_FOLDER


def list_page(token: str, folder: str, updated_at: dict | None, page_size: int = MAX_IDS_PER_DOWNLOAD) -> list[dict]:
  """
  Lists the files metadata for one dataset folder, following pagination.

  Args:
    token: The OAuth access token from get_token().
    folder: The dataset folder, e.g. "ActualTotalLoad_6.1.A_r3".
    updated_at: {"from": ..., "to": ...} (at most 31 days), or None for every file in the folder.
    page_size: Files per request; with fewer than page_size files returned, the listing is complete.

  Returns:
    The items from the responses' itemList, newest first.

  Raises:
    requests.HTTPError: If File Library API rejects the request
  """

  top_level = top_level_folder(folder)
  body = {
    "topLevelFolder": top_level,
    "typeSpecificAttributeMap": {"path": f"/{top_level}/{folder}/" if folder else f"/{top_level}/"},   # "" is the top-level folder itself
    "sorterList": [{"key": "lastUpdatedTimestamp", "ascending": False}],
    "pageInfo": {"pageIndex": 0, "pageSize": page_size},
  }
  if updated_at:
    body["updatedAt"] = updated_at

  items = []

  while True:
    response = http.post(
      LIST_URL,
      json=body,
      headers={"Authorization": f"Bearer {token}"},
      timeout=TIMEOUT_SECONDS
    )
    response.raise_for_status()

    page = response.json()["itemList"]
    items.extend(page)

    if len(page) < page_size:
      return items

    body["pageInfo"]["pageIndex"] += 1


def list_files(token: str, folder: str, updated_from: str | None = None, updated_to: str | None = None) -> list[dict]:
  """
  Lists the files metadata for one dataset folder: the files updated in a window, or every file.

  The API accepts windows of at most 31 days, so a longer window (e.g. after several failed runs)
  is split into MAX_WINDOW_DAYS chunks.

  Args:
    token: The OAuth access token from get_token().
    folder: The dataset folder, e.g. "ActualTotalLoad_6.1.A_r3".
    updated_from: Start of the window (the watermark), or None with updated_to=None for every file.
    updated_to: End of the window (this run's start time).

  Returns:
    The items, each file version once.

  Raises:
    requests.HTTPError: If File Library API rejects the request
  """

  if updated_from is None and updated_to is None:
    return list_page(token, folder, None)

  start = datetime.fromisoformat(updated_from.replace("Z", "+00:00"))
  end = datetime.fromisoformat(updated_to.replace("Z", "+00:00"))

  items, seen = [], set()
  while start < end:
    chunk_end = min(start + timedelta(days=MAX_WINDOW_DAYS), end)
    window = {"from": start.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "to": chunk_end.strftime("%Y-%m-%dT%H:%M:%S.000Z")}
    for item in list_page(token, folder, window):
      version = (item["fileId"], item["lastUpdatedTimestamp"])
      if version not in seen:   # a file updated exactly on a chunk boundary could appear in two chunks
        seen.add(version)
        items.append(item)
    start = chunk_end

  return items


def folder_exists(token: str, folder: str) -> bool:
  """
  Checks that a dataset folder exists: the API answers an unknown folder with an empty list, not an error.

  Args:
    token: The OAuth access token from get_token().
    folder: The dataset folder, e.g. "ActualTotalLoad_6.1.A_r3".

  Returns:
    True if the folder has at least one file.
  """

  return len(list_page(token, folder, None, page_size=1)) > 0


def download_file(token: str, folder: str, file_id: str) -> bytes:
  """
  Downloads a file from the ENTSO-E File Library.

  Args:
    token: The OAuth access token from get_token().
    folder: The dataset folder the file belongs to.
    file_id: The file ID from list_files().
  
  Returns:
    The file content as bytes.
  
  Raises:
    requests.HTTPError: If File Library API rejects the request
  """
  
  body = {
    "topLevelFolder": top_level_folder(folder),
    "fileIdList": [file_id],
    "downloadAsZip": False
  }


  response = http.post(
    DOWNLOAD_URL,
    json=body,
    headers={"Authorization": f"Bearer {token}"},
    timeout=TIMEOUT_SECONDS
  )
  response.raise_for_status()

  return response.content



def build_key_for_s3(folder: str, item: dict) -> str:
  """
  Builds the S3 key for one version of a File Library file.

  A file version is identified by its filename and its lastUpdatedTimestamp,
  so a retry builds the same key and IfNoneMatch blocks the duplicate.

  Args:
    folder: The dataset folder, e.g. "ActualTotalLoad_6.1.A_r3".
    item: One item from list_files().

  Returns:
    The S3 key, e.g. raw/file_library/<folder>/month=<yyyy_mm>/updated_at=<ts>/<filename>.
    month and updated_at are Hive-style partitions, so Glue/Athena/Spark read them as columns.
    month is the period the data covers, or "all" for single-file datasets (e.g. installed capacity).
  """

  filename = item["content"]["filename"]
  updated = datetime.fromisoformat(item["lastUpdatedTimestamp"])
  updated_at = updated.strftime("%Y%m%dT%H%M%SZ")   # basic ISO 8601 (no dashes or colons): colons in S3 keys break windows paths and spark path parsing

  return f"raw/file_library/{folder}/month={file_month(filename)}/updated_at={updated_at}/{filename}"


def file_month(filename: str) -> str:
  """
  Returns the data month of a File Library file.

  Args:
    filename: e.g. "2026_11_ActualTotalLoad_6.1.A_r3.csv".

  Returns:
    The month as "yyyy_mm" (monthly file names start with it), or "all" for single-file datasets that cover all periods.
  """

  match = re.match(r"(\d{4}_\d{2})_", filename)
  return match.group(1) if match else "all"


def write_raw_to_s3(bucket: str, key: str, content: bytes) -> bool:
  """
  Writes a file to S3.

  Args:
    bucket: The S3 bucket name.
    key: The S3 key.
    content: The file content as bytes.
  Returns:
    True if the file was written, False if it already exists (duplicate).
  Raises:
    botocore.exceptions.ClientError: If S3 rejects the request
  """

  try:
    s3.put_object(Bucket=bucket, Key=key, Body=content, IfNoneMatch="*") 
  except ClientError as e:
    if e.response["Error"]["Code"] == "PreconditionFailed":
      return False
    raise

  return True



def read_watermark_from_s3(bucket: str) -> str:
  """
  Reads the watermark from S3 (end of last successful run or INITIAL_WATERMARK for the initial run).

  Args:
    bucket: The S3 bucket name.
  Returns:
    The watermark as a string, e.g. "2026-11-07T00:00:00.000Z".
  Raises:
    botocore.exceptions.ClientError: If S3 rejects the request
  """

  try:
    response = s3.get_object(Bucket=bucket, Key=WATERMARK_KEY)
    return response["Body"].read().decode("utf-8")
  except ClientError as e:
    if e.response["Error"]["Code"] == "NoSuchKey":
      return INITIAL_WATERMARK
    raise


def save_watermark(bucket: str, watermark: str) -> None:
  """
  Saves the watermark to S3 (end of last successful run, so it will only be called after a successful run).

  Args:
    bucket: The S3 bucket name.
    watermark: The watermark as a string, e.g. "2026-11-07T00:00:00.000Z".
  Raises:
    botocore.exceptions.ClientError: If S3 rejects the request
  """

  s3.put_object(Bucket=bucket, Key=WATERMARK_KEY, Body=watermark.encode("utf-8"))


def exists_in_s3(bucket: str, key: str) -> bool:
  """
  Checks if a file exists in S3.

  Args:
    bucket: The S3 bucket name.
    key: The S3 key.

  Returns:
    True if the file exists, False otherwise.
  Raises:
    botocore.exceptions.ClientError: If S3 rejects the request
  """

  try:
    s3.head_object(Bucket=bucket, Key=key)
    return True
  except ClientError as e:
    if e.response["Error"]["Code"] == "404":   # head_object has no response body, so S3 returns the bare HTTP status as the code
      return False
    raise


def process_folder(token: str, bucket: str, folder: str, updated_from: str | None, updated_to: str | None, months: tuple[str, str] | None = None) -> int:
  """
  Processes one dataset folder from the ENTSO-E File Library.

  Args:
    token: The OAuth access token from get_token().
    bucket: The S3 bucket name.
    folder: The dataset folder, e.g. "ActualTotalLoad_6.1.A_r3".
    updated_from: Start of the window (see list_files); None with updated_to=None lists every file (backfill).
    updated_to: End of the window (see list_files).
    months: Optional (first, last) data months to keep, e.g. ("2023_01", "2025_12"), both included. Used by the backfill.
  Returns:
    The number of files written to S3.
  Raises:
    ValueError: If the folder does not exist in the File Library (the API returns an empty list, not an error).
  """

  files = list_files(token, folder, updated_from, updated_to)

  if not files and not folder_exists(token, folder):   # no new files is normal; a misspelled or removed folder is not
    raise ValueError(f"Folder {folder} does not exist in the File Library.")

  if months:
    first, last = months
    files = [item for item in files if first <= file_month(item["content"]["filename"]) <= last]   # "yyyy_mm" strings sort like dates; "all" falls outside any range

  written = 0

  for item in files:
    key = build_key_for_s3(folder, item)
    if exists_in_s3(bucket, key):
      continue  # skip if already exists (duplicate)
    content = download_file(token, folder, item["fileId"])
    if write_raw_to_s3(bucket, key, content):
      written += 1

  return written


def get_entsoe_credentials() -> tuple[str, str]:
  """
  Reads the ENTSO-E credentials from SSM Parameter Store.

  Returns:
    The username and password.
  Raises:
    botocore.exceptions.ClientError: If a parameter is missing or access is denied.
  """

  username = ssm.get_parameter(Name=SSM_USERNAME)["Parameter"]["Value"]
  password = ssm.get_parameter(Name=SSM_PASSWORD, WithDecryption=True)["Parameter"]["Value"]

  return username, password



def hours_missing_tomorrow(contents: list[bytes], value_column: str, today: datetime, tomorrow: datetime, day_after: datetime) -> dict[str, float]:
  """
  Finds the zones that have a forecast for today but not (or not fully) for tomorrow.

  Zones in Eastern Europe that publish by their own local day always miss the last 1 h of the Brussels day.

  Args:
    contents: The monthly files that cover today and tomorrow.
    value_column: The forecast column, e.g. "TotalLoad[MW]".
    today, tomorrow, day_after: The midnights, in UTC, where the market days start.

  Returns:
    The hours without a forecast for tomorrow per zone (and production type), e.g. {"BZN/CTA/CTY PT": 24.0}. Empty if nothing is missing.
  """

  seen_today = set()
  minutes_tomorrow = Counter()

  for content in contents:
    for row in csv.DictReader(io.StringIO(content.decode("utf-8-sig")), delimiter="\t"):
      if not row[value_column]:
        continue
      series = " ".join(filter(None, [row["AreaTypeCode"], row["AreaMapCode"], row.get("ProductionType")]))
      start = datetime.fromisoformat(row["DateTime(UTC)"]).replace(tzinfo=timezone.utc)
      if today <= start < tomorrow:
        seen_today.add(series)
      elif tomorrow <= start < day_after:
        minutes_tomorrow[series] += int(row["ResolutionCode"][2:-1])   # "PT15M" -> 15

  day_minutes = (day_after - tomorrow).total_seconds() / 60   # 23 or 25 hours when the clocks change
  missing = {series: (day_minutes - minutes_tomorrow[series]) / 60 for series in sorted(seen_today)}
  return {series: hours for series, hours in missing.items() if hours > 0}


def collect_pre_auction(bucket: str) -> dict:
  """
  Collects the day-ahead forecasts as they are before the auction, plus the export log.

  Files use the same keys as the daily run, so an unchanged file is never written twice, and the watermark is not touched.
  Each run also writes one small JSON record with fetched_at, the file versions that were current at that time
  (new to S3 or not) and the zones without a forecast for tomorrow.

  Args:
    bucket: The S3 bucket name.
  Returns:
    The record of the run.
  Raises:
    RuntimeError: If any folder or the export log fails. The record is still written.
  """

  fetched_at = datetime.now(timezone.utc)
  market_tz = ZoneInfo(MARKET_TIMEZONE)
  market_date = fetched_at.astimezone(market_tz).date()
  today, tomorrow, day_after = [
    datetime.combine(market_date + timedelta(days=n), clock(), market_tz).astimezone(timezone.utc) for n in range(3)
  ]
  months = {today.strftime("%Y_%m"), (day_after - timedelta(minutes=1)).strftime("%Y_%m")}   # two files around the turn of the month

  record = {
    "fetched_at": fetched_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
    "forecast_date": (market_date + timedelta(days=1)).isoformat(),
    "files": [],
    "hours_missing": {},
    "failed": [],
  }

  username, password = get_entsoe_credentials()

  def save(folder: str, item: dict) -> bytes:
    content = download_file(token, folder, item["fileId"])
    key = build_key_for_s3(folder, item)
    record["files"].append({"key": key, "new": write_raw_to_s3(bucket, key, content)})
    return content

  for folder, value_column in PRE_AUCTION_FOLDERS.items():
    try:
      token = get_token(username, password)
      items = [item for item in list_files(token, folder) if file_month(item["content"]["filename"]) in months]
      if not items:
        raise ValueError(f"No file for {sorted(months)} in {folder}.")
      contents = [save(folder, item) for item in items]
      record["hours_missing"][folder] = hours_missing_tomorrow(contents, value_column, today, tomorrow, day_after)
    except Exception as e:
      logging.exception(f"Folder {folder} failed to process: {e}")
      record["failed"].append(folder)

  try:
    token = get_token(username, password)
    log_item = next(item for item in list_files(token, "") if item["content"]["filename"] == EXPORT_LOG)
    save("Export_log_r3", log_item)
  except Exception as e:
    logging.exception(f"{EXPORT_LOG} failed to process: {e}")
    record["failed"].append(EXPORT_LOG)

  record_key = f"raw/file_library_runs/pre_auction/fetched_at={fetched_at.strftime('%Y%m%dT%H%M%SZ')}/run.json"
  write_raw_to_s3(bucket, record_key, json.dumps(record, indent=2).encode("utf-8"))
  print(json.dumps(record))

  if record["failed"]:
    raise RuntimeError(f"Pre-auction collection failed for: {record['failed']}.")

  return record


def lambda_handler(event: dict, context: object) -> dict:
  """
  Copies files from the file library to S3 for every folder.
  Note: a failed folder doesn't stop the others, but the run still fails at the end and the watermark is not updated.

  Backfill mode, for history the watermark never covered (files last updated before INITIAL_WATERMARK):
    {"backfill": {"folder": "EnergyPrices_12.1.D_r3.1", "months_from": "2023_01", "months_to": "2025_12"}}
  copies every file of that folder whose data month is in the range, whenever it was last updated,
  skips files already in S3, and leaves the watermark alone so the daily runs are not affected.

  Pre-auction mode, scheduled at 11:15 Brussels time (see collect_pre_auction):
    {"collection": "pre_auction"}

  Raises:
    RuntimeError: If any folder fails to process.
    ValueError: If the backfill folder is not one of DATASET_FOLDERS or VALUE_HISTORY_FOLDERS, or the collection is unknown.
  """

  bucket = os.environ["RAW_BUCKET"]

  collection = event.get("collection")
  if collection == "pre_auction":
    return collect_pre_auction(bucket)
  if collection:
    raise ValueError(f"Unknown collection {collection}.")   # a typo in the schedule must not start a full daily run

  window_end = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")  # this run's start time, taken before listing so nothing updated mid-run is missed

  backfill = event.get("backfill")
  if backfill:
    allowed = DATASET_FOLDERS + VALUE_HISTORY_FOLDERS
    if backfill["folder"] not in allowed:
      raise ValueError(f"Unknown backfill folder {backfill['folder']}. Expected one of {allowed}.")
    folders = [backfill["folder"]]
    window_start = window_end = None                                  # no date window: list every file, the months filter picks them
    months = (backfill["months_from"], backfill["months_to"])
  else:
    folders = DATASET_FOLDERS
    window_start = read_watermark_from_s3(bucket)                     # where the last successful window ended
    months = None

  username, password = get_entsoe_credentials()

  written = {}
  failed = []

  for folder in folders:
    start = time.perf_counter()
    try:
      token = get_token(username, password)   # getting a new token for each folder to avoid token expiration mid-run
      written[folder] = process_folder(token, bucket, folder, window_start, window_end, months)
      print(f"Folder {folder} processed successfully. {written[folder]} files written in {time.perf_counter() - start:.0f} s.")
    except Exception as e:
      logging.exception(f"Folder {folder} failed to process after {time.perf_counter() - start:.0f} s: {e}")
      failed.append(folder)

  if failed:
    raise RuntimeError(f"Folders that failed processing: {failed}. Watermark not updated.")

  if backfill:
    return {"Written Files": written, "Backfill months": months}   # the watermark belongs to the daily runs

  save_watermark(bucket, window_end)   # this window's end is the next window's start

  return {
    "Written Files": written,
    "Watermark": window_end}



if __name__ == "__main__":
  import dotenv

  dotenv.load_dotenv(override=True)  # in case credentials changed since last run
  print(lambda_handler({}, None))  # for local testing
