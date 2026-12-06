import argparse
import os
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep
from zipfile import BadZipFile, ZipFile
from zoneinfo import ZoneInfo

from cryptography.fernet import InvalidToken
from garmin_personal_api import GarminPersonalApiClient, GarminPersonalApiError, HttpError, PersonalApiAuthenticator

from coros.coros_client import CorosActivityUploadError, CorosClient
from garmin.sync_state import SyncState
from oss.ali_oss_client import AliOssClient
from oss.aws_oss_client import AwsOssClient
from utils.md5_utils import calculate_md5_file


LOOKBACK_DAYS = 7
PAGE_SIZE = 100
GARMIN_RETRY_DELAYS = (2, 6)


class GarminRequestError(RuntimeError):
    pass


def garmin_request(stage, request, *args, **kwargs):
    for delay in (*GARMIN_RETRY_DELAYS, None):
        try:
            return request(*args, **kwargs)
        except HttpError as error:
            status = error.status_code
            if delay is None or status not in (500, 502, 503, 504):
                raise GarminRequestError(f"Garmin Personal API {stage} failed (HTTP {status}).") from None
            print(f"Garmin Personal API {stage} returned HTTP {status}. Retrying in {delay}s.", flush=True)
            sleep(delay)


@contextmanager
def bearer_cache(token_path, encrypted_path, cipher):
    restored = None
    if encrypted_path and encrypted_path.is_file():
        try:
            restored = cipher.decrypt(encrypted_path.read_bytes())
        except InvalidToken:
            print("Discarding a Garmin bearer cache that could not be decrypted.")
            encrypted_path.unlink()
        else:
            token_path.touch(mode=0o600, exist_ok=False)
            token_path.write_bytes(restored)
    try:
        yield token_path
    finally:
        if encrypted_path and token_path.is_file():
            updated = token_path.read_bytes()
            if updated != restored:
                encrypted_path.parent.mkdir(parents=True, exist_ok=True)
                encrypted_path.write_bytes(cipher.encrypt(updated))


def list_activity_ids(garmin, start, today):
    ids = {}
    offset = 0
    while True:
        page = garmin_request(
            "activity listing", garmin.search_activities,
            start=offset, limit=PAGE_SIZE, start_date=start, end_date=today,
        )
        if not isinstance(page, list):
            raise ValueError("Unexpected Garmin activity list response.")
        if not page:
            return list(reversed(ids))
        previous_count = len(ids)
        for activity in page:
            activity_id = str(activity["activityId"])
            if not activity_id.isascii() or not activity_id.isdecimal() or int(activity_id) <= 0:
                raise ValueError("Garmin returned an invalid activity ID.")
            ids[activity_id] = None
        if len(ids) == previous_count:
            raise ValueError("Garmin returned a repeated activity page.")
        offset += len(page)


def download_activity(garmin, activity_id):
    data = garmin_request("activity download", garmin.download_activity, activity_id)
    try:
        with ZipFile(BytesIO(data)) as archive:
            if not any(Path(entry.filename).suffix.lower() in (".fit", ".tcx") and not entry.is_dir()
                       for entry in archive.infolist()):
                raise ValueError("Garmin ZIP contains no FIT or TCX activity.")
    except BadZipFile:
        raise ValueError("Garmin did not return a valid activity ZIP.") from None
    return data


class CorosUploader:
    def __init__(self, coros):
        self.coros = coros
        self.storage = None

    def connect(self):
        self.coros.login()
        if self.coros.regionId == 2:
            self.storage = AliOssClient(access_token=self.coros.accessToken)
        elif self.coros.regionId in (1, 3):
            self.storage = AwsOssClient(self.coros.accessToken, self.coros.regionId)
        else:
            raise ValueError("Unsupported COROS storage region.")

    def upload(self, path):
        if self.storage is None:
            self.connect()
        checksum = calculate_md5_file(path)
        object_name = f"{self.coros.userId}/{checksum}.zip"
        try:
            self.storage.multipart_upload(str(path), object_name)
        except Exception as error:
            # boto3 may wrap the service error in S3UploadFailedError.
            cause = error.__cause__ or error.__context__ or error
            response = getattr(cause, "response", None)
            code = getattr(cause, "code", None)
            if isinstance(response, dict):
                code = code or response.get("Error", {}).get("Code")
            self.storage = None
            if code not in ("ExpiredToken", "ExpiredTokenException", "SecurityTokenExpired"):
                raise
            self.connect()
            self.storage.multipart_upload(str(path), object_name)
        return object_name, checksum


def sync(garmin, uploader, store, state, today, directory, *, limit=25, preview=False):
    start = date.fromisoformat(state["start_date"])
    if state["last_scan"]:
        start = max(start, date.fromisoformat(state["last_scan"]) - timedelta(days=LOOKBACK_DAYS))
    activity_ids = list_activity_ids(garmin, start, today)
    statuses = state["activities"]
    candidates = [activity_id for activity_id in activity_ids if activity_id not in statuses]
    held = sum(status == "importing" for status in statuses.values())
    print(f"Garmin activities found: {len(activity_ids)}. New: {len(candidates)}. Unconfirmed: {held}.")
    if preview:
        if candidates:
            download_activity(garmin, candidates[0])
            print("Validated one Garmin activity ZIP.")
        return 0

    if store.head is None:
        store.save(state)
    failed = False
    imported = 0
    for activity_id in candidates[:limit]:
        path = directory / f"{activity_id}.zip"
        try:
            path.write_bytes(download_activity(garmin, activity_id))
            object_name, checksum = uploader.upload(path)
        except GarminRequestError as error:
            print(error)
            failed = True
            continue
        except Exception as error:
            print(f"Could not prepare an activity ({type(error).__name__}).")
            failed = True
            continue

        # Record the attempt before issuing the non-idempotent import request.
        statuses[activity_id] = "importing"
        store.save(state)
        try:
            confirmed = uploader.coros.uploadActivity(
                f"fit_zip/{object_name}", checksum, path.name, path.stat().st_size,
            )
        except CorosActivityUploadError:
            confirmed = False
        if not confirmed:
            print("COROS import could not be confirmed. Verify it before allowing another attempt.")
            held += 1
            continue
        statuses[activity_id] = "synced"
        store.save(state)
        imported += 1

    if not failed and len(candidates) <= limit and state["last_scan"] != today.isoformat():
        state["last_scan"] = today.isoformat()
        store.save(state)
    print(f"COROS imports confirmed: {imported}. Unconfirmed: {held}.")
    return int(failed or held > 0)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--preview", action="store_true")
    parser.add_argument("--start-date", type=date.fromisoformat)
    parser.add_argument("--rescan", action="store_true")
    parser.add_argument("--bearer-cache", type=Path)
    parser.add_argument("--limit", type=int, default=25)
    parser.add_argument("--remote", default="origin")
    recovery = parser.add_mutually_exclusive_group()
    recovery.add_argument("--pending", action="store_true")
    recovery.add_argument("--mark-imported")
    recovery.add_argument("--allow-retry")
    args = parser.parse_args()
    today = datetime.now(ZoneInfo("Asia/Taipei")).date()
    if args.limit < 1 or (args.start_date and args.start_date > today):
        parser.error("Use a positive limit and a start date no later than today.")

    try:
        store = SyncState(os.environ.get("GARMIN_SESSION_KEY", ""), args.remote)
        state = store.load()
        if args.pending or args.mark_imported or args.allow_retry:
            if state is None:
                parser.error("There is no saved sync state.")
            statuses = state["activities"]
            if args.pending:
                for activity_id, status in statuses.items():
                    if status == "importing":
                        print(activity_id)
                return 0
            activity_id = args.mark_imported or args.allow_retry
            if statuses.get(activity_id) != "importing":
                parser.error("This activity has no unconfirmed import.")
            if args.mark_imported:
                statuses[activity_id] = "synced"
            else:
                del statuses[activity_id]
                state["last_scan"] = None
            store.save(state)
            return 0

        if state is None:
            if not args.preview and args.start_date is None:
                parser.error("Choose a start date on the first sync to avoid reimporting older activities.")
            start = args.start_date or today - timedelta(days=LOOKBACK_DAYS)
            state = {"start_date": start.isoformat(), "last_scan": None, "activities": {}}
        elif args.start_date and args.start_date.isoformat() != state["start_date"]:
            parser.error("This repository already has a saved start date. Leave the input blank.")
        if args.rescan:
            state["last_scan"] = None

        api_key = os.environ.get("GARMIN_PERSONAL_API_KEY", "").strip()
        if not api_key:
            parser.error("Add GARMIN_PERSONAL_API_KEY to the environment or GitHub Actions secrets.")
        uploader = None
        if not args.preview:
            email = os.environ.get("COROS_EMAIL", "")
            password = os.environ.get("COROS_PASSWORD", "")
            if not email or not password:
                parser.error("COROS_EMAIL and COROS_PASSWORD are required to sync.")
            uploader = CorosUploader(CorosClient(email, password))
        with TemporaryDirectory(prefix="garmin-activity-") as temp:
            directory = Path(temp)
            with (
                bearer_cache(directory / "bearer.json", args.bearer_cache, store.cipher) as token_path,
                PersonalApiAuthenticator(bearer_token_cache_file=token_path) as auth,
            ):
                token = garmin_request("token exchange", auth.obtain_token, api_key)
                with GarminPersonalApiClient(token.access_token) as garmin:
                    return sync(garmin, uploader, store, state, today, directory, limit=args.limit, preview=args.preview)
    except GarminPersonalApiError:
        print("Garmin Personal API returned an invalid token or activity response.")
        return 1
    except (RuntimeError, ValueError) as error:
        print(error)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
