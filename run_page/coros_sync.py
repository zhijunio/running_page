import argparse
import asyncio
import datetime
import hashlib
import os
import sqlite3
import time
from pathlib import Path

import aiofiles
import httpx
from config import FOLDER_DICT, JSON_FILE, SQL_FILE

from utils import make_activities_file

COROS_URL_DICT = {
    "LOGIN_URL": "https://teamcnapi.coros.com/account/login",
    "DOWNLOAD_URL": "https://teamcnapi.coros.com/activity/detail/download",
    "ACTIVITY_LIST": "https://teamcnapi.coros.com/activity/query",
    "DELETE_URL": "https://teamcnapi.coros.com/activity/delete",
}

COROS_TYPE_DICT = {
    "gpx": 1,
    "fit": 4,
    "tcx": 3,
}


TIME_OUT = httpx.Timeout(240.0, connect=360.0)


class Coros:
    def __init__(self, account, password, is_only_running=False):
        self.account = account
        self.password = password
        self.is_only_running = is_only_running
        self.headers = None
        self.req = None

    async def login(self):
        url = COROS_URL_DICT.get("LOGIN_URL")
        headers = {
            "authority": "teamcnapi.coros.com",
            "accept": "application/json, text/plain, */*",
            "accept-language": "zh-CN,zh;q=0.9",
            "content-type": "application/json;charset=UTF-8",
            "dnt": "1",
            "origin": "https://t.coros.com",
            "referer": "https://t.coros.com/",
            "sec-ch-ua": '"Chromium";v="122", "Not(A:Brand";v="24", "Google Chrome";v="122"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"macOS"',
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-site",
            "user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        }
        data = {"account": self.account, "accountType": 2, "pwd": self.password}
        async with httpx.AsyncClient(timeout=TIME_OUT) as client:
            response = await client.post(url, json=data, headers=headers)
            resp_json = response.json()
            access_token = resp_json.get("data", {}).get("accessToken")
            if not access_token:
                raise Exception(  # noqa: TRY002
                    "============Login failed! please check your account and password==========="
                )
            self.headers = {
                "accesstoken": access_token,
                "cookie": f"CPL-coros-region=2; CPL-coros-token={access_token}",
            }
            self.req = httpx.AsyncClient(timeout=TIME_OUT, headers=self.headers)
        await client.aclose()

    async def init(self):
        await self.login()

    async def fetch_activity_ids_types(self, only_run):
        page_number = 1
        all_activities_ids_types = []

        mode_list_str = "100,101,102,103" if only_run else ""
        while True:
            url = f"{COROS_URL_DICT.get('ACTIVITY_LIST')}?&modeList={mode_list_str}&pageNumber={page_number}&size=20"
            response = await self.req.get(url)
            data = response.json()
            activities = data.get("data", {}).get("dataList", None)
            if not activities:
                break
            for activity in activities:
                label_id = activity["labelId"]
                sport_type = activity["sportType"]
                if label_id is None:
                    continue
                all_activities_ids_types.append(
                    {
                        "label_id": label_id,
                        "sport_type": sport_type,
                        "date": activity.get("date"),
                        "run_id": coros_start_time_to_run_id(
                            activity.get("startTime")
                        ),
                    }
                )

            print(
                f"[COROS] Listed page {page_number}: {len(activities)} activities",
                flush=True,
            )
            page_number += 1

        return all_activities_ids_types

    async def download_activity(self, label_id, sport_type, file_type, activity_date=None):
        date_label = format_activity_date(activity_date)
        print(
            f"[COROS] Downloading date={date_label} labelId={label_id}", flush=True
        )
        if sport_type == 101 and file_type == "gpx":
            print(
                f"[COROS] Skipped date={date_label} labelId={label_id}: "
                f"sport type {sport_type} is not supported in {file_type}",
                flush=True,
            )
            return None, None
        download_folder = FOLDER_DICT[file_type]
        download_url = (
            f"{COROS_URL_DICT.get('DOWNLOAD_URL')}?labelId={label_id}&sportType={sport_type}"
            f"&fileType={COROS_TYPE_DICT[file_type]}"
        )
        file_url = None
        fname = ""
        file_path = ""
        try:
            response = await self.req.post(download_url)
            resp_json = response.json()
            file_url = resp_json.get("data", {}).get("fileUrl")
            if not file_url:
                print(
                    f"[COROS] No file URL date={date_label} labelId={label_id}",
                    flush=True,
                )
                return None, None

            fname = os.path.basename(file_url)
            file_path = os.path.join(download_folder, fname)

            async with self.req.stream("GET", file_url) as response:
                response.raise_for_status()
                async with aiofiles.open(file_path, "wb") as f:
                    async for chunk in response.aiter_bytes():
                        await f.write(chunk)
            print(
                f"[COROS] Downloaded date={date_label} labelId={label_id}",
                flush=True,
            )
            return label_id, fname
        except httpx.HTTPStatusError as exc:
            print(f"[COROS] Download failed date={date_label} labelId={label_id}: {exc}")
        except Exception as exc:  # noqa: BLE001
            print(f"[COROS] Download error date={date_label} labelId={label_id}: {exc}")
        if file_path and os.path.exists(file_path):
            print(f"Delete the corrupted fit file: {fname}")
            os.remove(file_path)

        return None, None

    async def delete_activity(self, label_id, sport_type=None):
        # COROS API uses GET ?labelId=... (see @pinta365/coros deleteActivity).
        _ = sport_type
        url = f"{COROS_URL_DICT['DELETE_URL']}?labelId={label_id}"
        response = await self.req.get(url)
        try:
            return response.json()
        except ValueError:
            return {"result": "0000" if response.is_success else "1001"}

    async def clear_all_activities(self, only_run=False, page_size=50):
        """
        Delete every activity via COROS Team API (always re-fetch page 1).
        Returns (deleted_count, error_count).
        """
        deleted = 0
        errors = 0
        mode_list_str = "100,101,102,103" if only_run else ""
        while True:
            url = (
                f"{COROS_URL_DICT['ACTIVITY_LIST']}?&modeList={mode_list_str}"
                f"&pageNumber=1&size={page_size}"
            )
            response = await self.req.get(url)
            data = response.json()
            activities = data.get("data", {}).get("dataList") or []
            if not activities:
                break
            for activity in activities:
                label_id = activity.get("labelId")
                if label_id is None:
                    continue
                sport_type = activity.get("sportType")
                result = await self.delete_activity(label_id, sport_type)
                if result.get("result") == "0000":
                    deleted += 1
                else:
                    errors += 1
                    print(
                        f"delete failed labelId={label_id} sportType={sport_type}: "
                        f"{result.get('message')} ({result.get('result')})"
                    )
        return deleted, errors


def get_downloaded_ids(folder):
    return [i.split(".")[0] for i in os.listdir(folder) if not i.startswith(".")]


def get_synced_run_ids(db_path):
    if not os.path.isfile(db_path):
        return set()

    db_uri = f"{Path(db_path).resolve().as_uri()}?mode=ro"
    with sqlite3.connect(db_uri, uri=True) as connection:
        try:
            rows = connection.execute("SELECT run_id FROM activities")
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return set()
            raise
        return {row[0] for row in rows}


def coros_start_time_to_run_id(start_time):
    if start_time is None:
        return None
    timestamp = int(start_time)
    # FIT import creates run_id from the activity timestamp in milliseconds.
    return timestamp * 1000 if timestamp < 10_000_000_000 else timestamp


def format_activity_date(value):
    if value is None:
        return "unknown"
    try:
        return datetime.datetime.strptime(str(value), "%Y%m%d").date().isoformat()
    except ValueError:
        return str(value)


async def download_and_generate(account, password, only_run, file_type):
    folder = FOLDER_DICT[file_type]
    downloaded_ids = set(get_downloaded_ids(folder))
    synced_run_ids = get_synced_run_ids(SQL_FILE)
    coros = Coros(account, password)
    print("[COROS] Logging in and fetching activity list", flush=True)
    await coros.init()
    activity_infos = await coros.fetch_activity_ids_types(only_run=only_run)
    db_matched_count = sum(
        activity["run_id"] in synced_run_ids
        for activity in activity_infos
        if activity["run_id"] is not None
    )
    to_download = [
        activity
        for activity in activity_infos
        if activity["run_id"] not in synced_run_ids
        and str(activity["label_id"]) not in downloaded_ids
    ]
    print(f"activity_ids: {len(activity_infos)}")
    print(f"activities_already_in_db: {db_matched_count}")
    print(f"local_fit_files: {len(downloaded_ids)}")
    print(f"to_download: {len(to_download)}")

    start_time = time.time()
    await gather_with_concurrency(
        10,
        [
            coros.download_activity(
                activity["label_id"],
                activity["sport_type"],
                file_type,
                activity["date"],
            )
            for activity in to_download
        ],
    )
    print(f"Download finished. Elapsed {time.time()-start_time} seconds")
    await coros.req.aclose()
    print("[COROS] Rebuilding activities database and JSON", flush=True)

    def log_import_progress(track, index, total):
        activity_date = track.start_time_local.date().isoformat()
        print(
            f"[COROS] Recording activity {index}/{total} date={activity_date}",
            flush=True,
        )

    make_activities_file(
        SQL_FILE,
        folder,
        JSON_FILE,
        file_type,
        progress_callback=log_import_progress,
    )
    print("[COROS] Sync complete", flush=True)


async def gather_with_concurrency(n, tasks):
    semaphore = asyncio.Semaphore(n)

    async def sem_task(task):
        async with semaphore:
            return await task

    return await asyncio.gather(*(sem_task(task) for task in tasks))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("account", nargs="?", help="input coros account")

    parser.add_argument("password", nargs="?", help="input coros password")

    parser.add_argument(
        "--only-run",
        dest="only_run",
        action="store_true",
        help="if is only for running",
    )

    parser.add_argument(
        "--tcx",
        dest="download_file_type",
        action="store_const",
        const="tcx",
        default="fit",
        help="to download personal documents or ebook",
    )
    parser.add_argument(
        "--gpx",
        dest="download_file_type",
        action="store_const",
        const="gpx",
        default="fit",
        help="to download personal documents or ebook",
    )
    options = parser.parse_args()

    account = options.account
    password = options.password
    is_only_running = options.only_run
    file_type = options.download_file_type
    file_type = file_type if file_type in ["gpx", "tcx", "fit"] else "fit"
    encrypted_pwd = hashlib.md5(password.encode()).hexdigest()

    asyncio.run(
        download_and_generate(account, encrypted_pwd, is_only_running, file_type)
    )
