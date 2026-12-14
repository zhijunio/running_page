import argparse
import base64
import json
import math
import os
import time
import xml.etree.ElementTree as ET
import zlib
from collections import namedtuple
from datetime import UTC, datetime, timedelta
from xml.dom import minidom

import eviltransform
import gpxpy
import polyline
import requests
from config import (
    GPX_FOLDER,
    JSON_FILE,
    SQL_FILE,
    TCX_FOLDER,
    run_map,
    start_point,
)
from Crypto.Cipher import AES
from generator import Generator

from utils import adjust_time

KEEP_SPORT_TYPES = ["running", "cycling"]
KEEP2STRAVA = {
    "outdoorWalking": "Walk",
    "outdoorRunning": "Run",
    "outdoorCycling": "Ride",
    "indoorRunning": "VirtualRun",
    "mountaineering": "Hiking",
}
KEEP2TCX = {
    "outdoorWalking": "Other",
    "outdoorRunning": "Running",
    "outdoorCycling": "Biking",
    "indoorRunning": "Running",
    "mountaineering": "Other",
}

# need to test
LOGIN_API = "https://api.gotokeep.com/v1.1/users/login"
RUN_DATA_API = "https://api.gotokeep.com/pd/v3/stats/detail?dateUnit=all&type={sport_type}&lastDate={last_date}"
RUN_LOG_API = "https://api.gotokeep.com/pd/v3/{sport_type}log/{run_id}"

HR_FRAME_THRESHOLD_IN_DECISECOND = 100  # Maximum time difference to consider a data point as the nearest, the unit is decisecond(分秒)

TIMESTAMP_THRESHOLD_IN_DECISECOND = 3_600_000  # Threshold for target timestamp adjustment, the unit of timestamp is decisecond(分秒), so the 3_600_000 stands for 100 hours sports time. 100h = 100 * 60 * 60 * 10

# If your points need trans from gcj02 to wgs84 coordinate which use by Mapbox
TRANS_GCJ02_TO_WGS84 = True

FULL_KM_LAP_METERS = 1000.0
MIN_REMAINDER_LAP_METERS = 1.0


def login(session, mobile, password):
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:78.0) Gecko/20100101 Firefox/78.0",
        "Content-Type": "application/x-www-form-urlencoded;charset=utf-8",
    }
    data = {"mobile": mobile, "password": password}
    r = session.post(LOGIN_API, headers=headers, data=data)
    print(r.json())
    if r.ok:
        token = r.json()["data"]["token"]
        headers["Authorization"] = f"Bearer {token}"
        return session, headers
    return None, None


def get_to_download_runs_ids(session, headers, sport_type):
    last_date = 0
    result = []

    while 1:
        r = session.get(
            RUN_DATA_API.format(sport_type=sport_type, last_date=last_date),
            headers=headers,
        )
        if r.ok:
            run_logs = r.json()["data"]["records"]

            for i in run_logs:
                logs = [j["stats"] for j in i["logs"]]
                result.extend(k["id"] for k in logs if not k["isDoubtful"])
            last_date = r.json()["data"]["lastTimestamp"]
            since_time = datetime.fromtimestamp(last_date // 1000, tz=UTC)
            print(f"pares keep ids data since {since_time}")
            time.sleep(1)  # spider rule
            if not last_date:
                break
    return result


def get_single_run_data(session, headers, run_id, sport_type):
    r = session.get(
        RUN_LOG_API.format(sport_type=sport_type, run_id=run_id), headers=headers
    )
    if r.ok:
        return r.json()


def decode_runmap_data(text, is_geo=False):
    _bytes = base64.b64decode(text)
    key = "NTZmZTU5OzgyZzpkODczYw=="
    iv = "MjM0Njg5MjQzMjkyMDMwMA=="
    if is_geo:
        cipher = AES.new(base64.b64decode(key), AES.MODE_CBC, base64.b64decode(iv))
        _bytes = cipher.decrypt(_bytes)
    run_points_data = zlib.decompress(_bytes, 16 + zlib.MAX_WBITS)
    run_points_data = json.loads(run_points_data)
    return run_points_data


def _decode_activity_hr_series(run_data):
    heart_rate = run_data.get("heartRate") or {}
    encoded = heart_rate.get("heartRates")
    if not encoded:
        return []
    try:
        return decode_runmap_data(encoded)
    except Exception:  # noqa: BLE001
        return []


def _hr_sample_value(item):
    for key in ("beatsPerMinute", "bpm", "heartRate", "value", "hr"):
        sample = _positive_metric(item.get(key))
        if sample is not None:
            return sample
    return None


def _series_timestamp_to_deciseconds(raw_timestamp, activity_duration_seconds, start_time_ms):
    if raw_timestamp is None:
        return None
    ts = float(raw_timestamp)
    if ts > TIMESTAMP_THRESHOLD_IN_DECISECOND:
        return int(ts - start_time_ms // 100)
    if activity_duration_seconds > 0 and ts <= activity_duration_seconds + 120:
        return round(ts * 10)
    return int(ts)


def _normalize_hr_series(hr_data_list, start_time_ms, activity_duration_seconds):
    normalized = []
    for item in hr_data_list:
        timestamp = _series_timestamp_to_deciseconds(
            item.get("timestamp"),
            activity_duration_seconds,
            start_time_ms,
        )
        value = _hr_sample_value(item)
        if timestamp is not None and value is not None:
            normalized.append({"timestamp": timestamp, "beatsPerMinute": value})
    normalized.sort(key=lambda sample: sample["timestamp"])
    return normalized


def _average_hr_between_deciseconds(hr_series, start_ds, end_ds):
    end_bound = float("inf") if end_ds is None else int(end_ds)
    values = [
        sample["beatsPerMinute"]
        for sample in hr_series
        if int(start_ds or 0) <= sample["timestamp"] < end_bound
    ]
    if not values:
        return None
    return sum(values) / len(values)


def _average_hr_whole_series(hr_series):
    if not hr_series:
        return None
    values = [sample["beatsPerMinute"] for sample in hr_series]
    return sum(values) / len(values)


def _fill_lap_specs_hr_from_stream(lap_specs, hr_series):
    if not lap_specs or not hr_series:
        return
    for index, spec in enumerate(lap_specs):
        if _positive_metric(spec.get("average_heart_rate")) is not None:
            continue
        start_ds = spec.get("start_timestamp_ds") or 0
        end_ds = (
            lap_specs[index + 1].get("start_timestamp_ds")
            if index + 1 < len(lap_specs)
            else None
        )
        average = _average_hr_between_deciseconds(hr_series, start_ds, end_ds)
        if average is not None:
            spec["average_heart_rate"] = average


def _resolve_point_hr(point, hr_series, start_time_ms, activity_duration_seconds):
    current = point.get("currentHeartRate")
    if current and current > 0:
        return int(current)
    timestamp = int(point.get("timestamp") or 0)
    matched = find_nearest_hr(
        hr_series,
        timestamp,
        start_time_ms,
        activity_duration_seconds=activity_duration_seconds,
    )
    if matched:
        return int(matched)
    return None


def parse_raw_data_to_nametuple(
    run_data,
    old_gpx_ids,
    old_tcx_ids,
    with_gpx=False,
    with_tcx=False,
):
    run_data = run_data["data"]
    run_points_data = []
    run_points_data_gpx = []

    # 5898009e387e28303988f3b7_9223370441312156007_rn middle
    keep_id = run_data["id"].split("_")[1]

    start_time = run_data["startTime"]
    avg_heart_rate = None
    elevation_gain = None
    decoded_hr_data = []
    if run_data["heartRate"]:
        avg_heart_rate = run_data["heartRate"].get("averageHeartRate", None)
        heart_rate_data = run_data["heartRate"].get("heartRates", None)
        if heart_rate_data:
            decoded_hr_data = _normalize_hr_series(
                decode_runmap_data(heart_rate_data),
                start_time,
                run_data.get("duration") or 0,
            )
        # fix #66
        if avg_heart_rate and avg_heart_rate < 0:
            avg_heart_rate = None

    if run_data["geoPoints"]:
        run_points_data = decode_runmap_data(run_data["geoPoints"], True)
        run_points_data_gpx = run_points_data
        if TRANS_GCJ02_TO_WGS84:
            run_points_data = [
                list(eviltransform.gcj2wgs(p["latitude"], p["longitude"]))
                for p in run_points_data
            ]
            for i, p in enumerate(run_points_data_gpx):
                p["latitude"] = run_points_data[i][0]
                p["longitude"] = run_points_data[i][1]

        for p in run_points_data_gpx:
            if "timestamp" not in p:
                if "unixTimestamp" in p:
                    p["timestamp"] = p["unixTimestamp"]
                else:
                    p["timestamp"] = 0
            p_hr = _resolve_point_hr(
                p,
                decoded_hr_data,
                start_time,
                run_data.get("duration") or 0,
            )
            if p_hr:
                p["hr"] = p_hr
            p_cadence = _resolve_point_cadence(p)
            if p_cadence:
                p["cadence"] = round(p_cadence)

        if (
            run_data["dataType"].startswith("outdoor")
            or run_data["dataType"] == "mountaineering"
        ) and with_gpx:
            gpx_data = parse_points_to_gpx(
                run_points_data_gpx, start_time, KEEP2STRAVA[run_data["dataType"]]
            )
            elevation_gain = gpx_data.get_uphill_downhill().uphill
            if str(keep_id) not in old_gpx_ids:
                download_keep_gpx(gpx_data.to_xml(), str(keep_id))
    else:
        print(f"ID {keep_id} no gps data")

    if (
        with_tcx
        and run_data["dataType"] in KEEP2TCX
        and (
            run_data["dataType"].startswith("outdoor")
            or run_data["dataType"] == "mountaineering"
        )
    ):
        tcx_data = parse_points_to_tcx(
            run_data,
            run_points_data_gpx,
            KEEP2TCX[run_data["dataType"]],
        )
        if str(keep_id) not in old_tcx_ids:
            download_keep_tcx(tcx_data.toprettyxml(), str(keep_id))

    polyline_str = polyline.encode(run_points_data) if run_points_data else ""
    start_latlng = start_point(*run_points_data[0]) if run_points_data else None
    start_date = datetime.fromtimestamp(start_time // 1000, tz=UTC)
    tz_name = run_data.get("timezone", "")
    start_date_local = adjust_time(start_date, tz_name)
    end = datetime.fromtimestamp(run_data["endTime"] // 1000, tz=UTC)
    end_local = adjust_time(end, tz_name)
    if not run_data["duration"]:
        print(f"ID {keep_id} has no total time just ignore please check")
        return
    d = {
        "id": int(keep_id),
        "name": f"{KEEP2STRAVA[run_data['dataType']]} from keep",
        # future to support others workout now only for run
        "type": f"{KEEP2STRAVA[(run_data['dataType'])]}",
        "subtype": f"{KEEP2STRAVA[(run_data['dataType'])]}",
        "start_date": datetime.strftime(start_date, "%Y-%m-%d %H:%M:%S"),
        "end": datetime.strftime(end, "%Y-%m-%d %H:%M:%S"),
        "start_date_local": datetime.strftime(start_date_local, "%Y-%m-%d %H:%M:%S"),
        "end_local": datetime.strftime(end_local, "%Y-%m-%d %H:%M:%S"),
        "length": run_data["distance"],
        "average_heartrate": int(avg_heart_rate) if avg_heart_rate else None,
        "map": run_map(polyline_str),
        "start_latlng": start_latlng,
        "distance": run_data["distance"],
        "moving_time": timedelta(seconds=run_data["duration"]),
        # "elapsed_time": timedelta(
        #     seconds=int((run_data["endTime"] - run_data["startTime"]) // 1000)
        # ),
        "elapsed_time": timedelta(seconds=run_data["duration"]),
        "average_speed": run_data["distance"] / run_data["duration"],
        "elevation_gain": elevation_gain,
        "location_country": str(run_data.get("region", "")),
    }
    return namedtuple("x", d.keys())(*d.values())


def get_all_keep_tracks(
    email,
    password,
    old_tracks_ids,
    keep_sports_data_api,
    with_gpx=False,
    with_tcx=False,
):
    if with_gpx and not os.path.exists(GPX_FOLDER):
        os.mkdir(GPX_FOLDER)
    if with_tcx and not os.path.exists(TCX_FOLDER):
        os.mkdir(TCX_FOLDER)
    s = requests.Session()
    s, headers = login(s, email, password)
    if s is None:
        print("Login failed, please check your username and password.")
        return []
    tracks = []
    for api in keep_sports_data_api:
        runs = get_to_download_runs_ids(s, headers, api)
        new_runs = [run for run in runs if run.split("_")[1] not in old_tracks_ids]
        print(f"{len(new_runs)} new keep {api} data to generate")
        old_gpx_ids = []
        if with_gpx:
            old_gpx_ids = os.listdir(GPX_FOLDER)
            old_gpx_ids = [
                i.split(".")[0] for i in old_gpx_ids if not i.startswith(".")
            ]
        old_tcx_ids = []
        if with_tcx:
            old_tcx_ids = os.listdir(TCX_FOLDER)
            old_tcx_ids = [
                i.split(".")[0] for i in old_tcx_ids if not i.startswith(".")
            ]
        for run in runs:
            keep_id = run.split("_")[1]
            is_new_track = keep_id not in old_tracks_ids
            if not is_new_track and not (with_gpx or with_tcx):
                continue
            print(f"parsing keep id {run}")
            try:
                run_data = get_single_run_data(s, headers, run, api)
                track = parse_raw_data_to_nametuple(
                    run_data,
                    old_gpx_ids,
                    old_tcx_ids,
                    with_gpx,
                    with_tcx,
                )
                if is_new_track and track is not None:
                    tracks.append(track)
            except Exception as e:  # noqa: BLE001
                print(f"Something wrong paring keep id {run}: " + str(e))
    return tracks


def parse_points_to_gpx(run_points_data, start_time, sport_type):
    """
    Convert run points data to GPX format.

    Args:
        run_id (str): The ID of the run.
        run_points_data (list of dict): A list of run data points.
        start_time (int): The start time for adjusting timestamps. Note that the unit of the start_time is millisecond

    Returns:
        gpx_data (str): GPX data in string format.
    """
    points_dict_list = []
    # early timestamp fields in keep's data stands for delta time, but in newly data timestamp field stands for exactly time,
    # so it doesn't need to plus extra start_time
    if (
        run_points_data
        and run_points_data[0]["timestamp"] > TIMESTAMP_THRESHOLD_IN_DECISECOND
    ):
        start_time = 0

    for point in run_points_data:
        points_dict = {
            "latitude": point["latitude"],
            "longitude": point["longitude"],
            # note that the timestamp of a point is decisecond(分秒)
            "time": datetime.fromtimestamp(
                (start_time // 1000 + point["timestamp"] // 10),
                tz=UTC,
            ),
            "elevation": point.get("altitude"),
            "hr": point.get("hr"),
        }
        points_dict_list.append(points_dict)
    gpx = gpxpy.gpx.GPX()
    gpx.nsmap["gpxtpx"] = "http://www.garmin.com/xmlschemas/TrackPointExtension/v1"
    gpx_track = gpxpy.gpx.GPXTrack()
    gpx_track.name = "gpx from keep"
    gpx_track.type = sport_type
    gpx.tracks.append(gpx_track)

    # Create first segment in our GPX track:
    gpx_segment = gpxpy.gpx.GPXTrackSegment()
    gpx_track.segments.append(gpx_segment)
    for p in points_dict_list:
        point = gpxpy.gpx.GPXTrackPoint(
            latitude=p["latitude"],
            longitude=p["longitude"],
            time=p["time"],
            elevation=p.get("elevation"),
        )
        if p.get("hr") is not None:
            gpx_extension_hr = ET.fromstring(
                f"""<gpxtpx:TrackPointExtension xmlns:gpxtpx="http://www.garmin.com/xmlschemas/TrackPointExtension/v1">
                    <gpxtpx:hr>{p["hr"]}</gpxtpx:hr>
                    </gpxtpx:TrackPointExtension>
                    """
            )
            point.extensions.append(gpx_extension_hr)
        gpx_segment.points.append(point)
    return gpx


def _tcx_time_base_ms(start_time_ms, run_points_data):
    time_base_ms = start_time_ms
    if (
        run_points_data
        and run_points_data[0].get("timestamp", 0) > TIMESTAMP_THRESHOLD_IN_DECISECOND
    ):
        time_base_ms = 0
    return time_base_ms


def _tcx_point_time_iso(time_base_ms, timestamp_decisecond):
    timestamp_ms = time_base_ms + int(timestamp_decisecond or 0) * 100
    return datetime.fromtimestamp(timestamp_ms / 1000, tz=UTC).isoformat(
        timespec="milliseconds"
    ).replace("+00:00", "Z")


def _cross_km_timestamp_to_deciseconds(
    raw_timestamp,
    activity_duration_seconds,
    cumulative_duration_seconds=None,
):
    """Map crossKm timestamp to geoPoint deciseconds (分秒).

    Keep uses seconds on newer records and deciseconds on older ones. When
    cumulative_duration_seconds (split totalDuration) is available, match units.
    """
    if raw_timestamp is None:
        return 0
    ts = float(raw_timestamp)
    if cumulative_duration_seconds is not None:
        cum = float(cumulative_duration_seconds)
        tolerance = max(5.0, cum * 0.08)
        if abs(ts - cum) <= tolerance:
            return round(ts * 10)
        if abs(ts - cum * 10) <= max(50.0, cum * 10 * 0.08):
            return round(ts)
    if activity_duration_seconds > 0 and ts <= activity_duration_seconds + 120:
        return round(ts * 10)
    return int(ts)


def _format_tcx_seconds(seconds):
    return f"{float(seconds):.3f}"


def _resolve_point_cadence(point):
    for key in (
        "currentStepFrequency",
        "stepFrequency",
        "averageStepFrequency",
        "cadence",
        "spm",
    ):
        cadence = _positive_metric(point.get(key))
        if cadence is not None:
            return cadence
    return None


def _haversine_meters(point_a, point_b):
    lat1 = math.radians(float(point_a["latitude"]))
    lon1 = math.radians(float(point_a["longitude"]))
    lat2 = math.radians(float(point_b["latitude"]))
    lon2 = math.radians(float(point_b["longitude"]))
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    chord = (
        math.sin(dlat / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    )
    return 6371000.0 * 2 * math.asin(min(1.0, math.sqrt(chord)))


def _cross_km_timestamp_to_seconds(
    raw_timestamp,
    activity_duration_seconds,
    cumulative_duration_seconds=None,
):
    deciseconds = _cross_km_timestamp_to_deciseconds(
        raw_timestamp,
        activity_duration_seconds,
        cumulative_duration_seconds,
    )
    return deciseconds / 10.0


def _split_lap_duration_seconds(
    prev_dur,
    split,
    prev_split,
    total_duration,
):
    split_total_dur = float(split.get("totalDuration") or 0)
    lap_dur = split_total_dur - prev_dur
    remaining = max(0.0, float(total_duration) - float(prev_dur))
    if lap_dur <= 0 or lap_dur > remaining + 1 or lap_dur > 2400:
        lap_dur = None
    if lap_dur is None and prev_split is not None:
        start_seconds = _cross_km_timestamp_to_seconds(
            prev_split.get("timestamp"),
            total_duration,
            prev_split.get("totalDuration"),
        )
        end_seconds = _cross_km_timestamp_to_seconds(
            split.get("timestamp"),
            total_duration,
            split.get("totalDuration"),
        )
        if end_seconds > start_seconds:
            lap_dur = end_seconds - start_seconds
    if lap_dur is None:
        lap_dur = max(0.0, split_total_dur - prev_dur)
    return min(max(0.0, lap_dur), remaining)


def _partial_lap_seconds(total_duration, prev_dur, partial_split=None):
    remaining = max(0.0, float(total_duration) - float(prev_dur))
    if partial_split is not None and remaining > 0:
        end_total = float(partial_split.get("totalDuration") or 0)
        if prev_dur < end_total <= total_duration:
            return min(remaining, end_total - prev_dur)
        for key in ("duration", "lapDuration", "totalTime"):
            segment_duration = partial_split.get(key)
            if segment_duration is not None:
                return min(remaining, max(0.0, float(segment_duration)))
    return remaining


def _append_trackpoint_run_cadence_extensions(trackpoint, cadence):
    metric = _positive_metric(cadence)
    if metric is None:
        return
    extensions = ET.SubElement(trackpoint, "Extensions")
    tpx = ET.SubElement(extensions, "ns3:TPX")
    run_cadence = ET.SubElement(tpx, "ns3:RunCadence")
    run_cadence.text = str(round(metric))


def _append_lap_cadence_extensions(lap_element, average_cadence, maximum_cadence=None):
    average = _positive_metric(average_cadence)
    maximum = _positive_metric(maximum_cadence)
    if average is None and maximum is None:
        return
    extensions = ET.SubElement(lap_element, "Extensions")
    lx = ET.SubElement(extensions, "ns3:LX")
    if average is not None:
        ET.SubElement(lx, "ns3:AvgRunCadence").text = str(round(average))
    if maximum is not None:
        ET.SubElement(lx, "ns3:MaxRunCadence").text = str(round(maximum))


def _append_tcx_trackpoint(track, point, time_base_ms, sport_type="Running"):
    tp = ET.Element("Trackpoint")
    track.append(tp)
    time_label = ET.Element("Time")
    time_label.text = _tcx_point_time_iso(time_base_ms, point.get("timestamp"))
    tp.append(time_label)
    latitude = point.get("latitude")
    longitude = point.get("longitude")
    if latitude is not None and longitude is not None:
        position = ET.Element("Position")
        tp.append(position)
        lati = ET.Element("LatitudeDegrees")
        lati.text = str(latitude)
        position.append(lati)
        longi = ET.Element("LongitudeDegrees")
        longi.text = str(longitude)
        position.append(longi)
    altitude = point.get("altitude")
    if altitude is not None:
        altitude_meters = ET.Element("AltitudeMeters")
        altitude_meters.text = str(altitude)
        tp.append(altitude_meters)
    cumulative_distance = point.get("cumulative_distance_meters")
    if cumulative_distance is not None:
        distance_el = ET.Element("DistanceMeters")
        distance_el.text = f"{float(cumulative_distance):.2f}"
        tp.append(distance_el)
    hr_value = _positive_metric(point.get("hr"))
    if hr_value is not None:
        bpm = ET.Element("HeartRateBpm")
        bpm_value = ET.Element("Value")
        bpm.append(bpm_value)
        bpm_value.text = str(round(hr_value))
        tp.append(bpm)
    cadence = _resolve_point_cadence(point)
    if cadence is not None:
        if sport_type == "Biking":
            cadence_el = ET.Element("Cadence")
            cadence_el.text = str(round(cadence))
            tp.append(cadence_el)
        else:
            _append_trackpoint_run_cadence_extensions(tp, cadence)


def _append_tcx_track(
    lap_element,
    run_points_data,
    time_base_ms,
    sport_type="Running",
    distance_offset=0.0,
    activity_distance=None,
):
    track = ET.Element("Track")
    lap_element.append(track)
    if not run_points_data:
        return
    points_with_distance = []
    cumulative_distance = float(distance_offset)
    previous_point = None
    for point in run_points_data:
        if previous_point is not None:
            cumulative_distance += _haversine_meters(previous_point, point)
        point_with_distance = dict(point)
        point_with_distance["cumulative_distance_meters"] = cumulative_distance
        points_with_distance.append(point_with_distance)
        previous_point = point
    route_distance = cumulative_distance - float(distance_offset)
    if activity_distance is not None and route_distance > 0:
        distance_scale = float(activity_distance) / route_distance
        for point in points_with_distance:
            point["cumulative_distance_meters"] = float(distance_offset) + (
                point["cumulative_distance_meters"] - float(distance_offset)
            ) * distance_scale
    for point_with_distance in points_with_distance:
        _append_tcx_trackpoint(
            track,
            point_with_distance,
            time_base_ms,
            sport_type,
        )


def _positive_metric(value):
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return number


def _split_heart_rate(split):
    if not split:
        return None
    for key in (
        "averageHeartRate",
        "avgHeartRate",
        "meanHeartRate",
        "averageHeartRateBpm",
        "heartRate",
        "hr",
    ):
        heart_rate = _positive_metric(split.get(key))
        if heart_rate is not None:
            return heart_rate
    nested = split.get("heartRate")
    if isinstance(nested, dict):
        return _split_heart_rate(nested)
    return None


def _split_max_heart_rate(split):
    if not split:
        return None
    for key in ("maxHeartRate", "maximumHeartRate", "maxHeartRateBpm"):
        heart_rate = _positive_metric(split.get(key))
        if heart_rate is not None:
            return heart_rate
    return None


def _average_cadence(data):
    for key in (
        "averageStepFrequency",
        "avgStepFrequency",
        "averageStepCadence",
        "avgStepCadence",
        "averageCadence",
        "avgCadence",
        "avgStepRate",
        "stepFrequency",
    ):
        cadence = _positive_metric(data.get(key))
        if cadence is not None:
            return cadence
    return None


def _maximum_cadence(data):
    for key in ("maxStepFrequency", "maximumStepFrequency", "maxCadence"):
        cadence = _positive_metric(data.get(key))
        if cadence is not None:
            return cadence
    return None


def _split_calories(split):
    if not split:
        return None
    for key in ("calorie", "calories"):
        value = split.get(key)
        if value is not None:
            try:
                return max(0, round(float(value)))
            except (TypeError, ValueError):
                pass
    return None


def _point_cadence_stats(points):
    values = [
        cadence
        for point in points
        if (cadence := _resolve_point_cadence(point)) is not None
    ]
    if not values:
        return None, None
    return sum(values) / len(values), max(values)


def _distribute_lap_calories(total_calories, lap_specs):
    total = max(0, round(float(total_calories or 0)))
    durations = [max(0.0, float(spec["total_time_seconds"])) for spec in lap_specs]
    duration_sum = sum(durations)
    if not lap_specs or duration_sum <= 0:
        return [0] * len(lap_specs)
    allocated = []
    elapsed = 0.0
    previous_calories = 0
    for duration in durations:
        elapsed += duration
        cumulative_calories = round(total * elapsed / duration_sum)
        allocated.append(cumulative_calories - previous_calories)
        previous_calories = cumulative_calories
    return allocated


def _append_lap_heart_rate(
    lap_element, average_heart_rate, maximum_heart_rate=None
):
    average = _positive_metric(average_heart_rate)
    if average is not None:
        avg_el = ET.SubElement(lap_element, "AverageHeartRateBpm")
        ET.SubElement(avg_el, "Value").text = str(round(average))
    maximum = _positive_metric(maximum_heart_rate)
    if maximum is not None:
        max_el = ET.SubElement(lap_element, "MaximumHeartRateBpm")
        ET.SubElement(max_el, "Value").text = str(round(maximum))


def _append_lap_cadence(lap_element, cadence, sport_type):
    metric = _positive_metric(cadence)
    if metric is not None and sport_type == "Biking":
        cadence_el = ET.Element("Cadence")
        cadence_el.text = str(round(metric))
        lap_element.append(cadence_el)


def _append_tcx_lap_metrics(
    lap_element,
    *,
    total_time_seconds,
    distance_meters,
    average_heart_rate=None,
    maximum_heart_rate=None,
    average_cadence=None,
    calories=None,
    trigger_method=None,
    sport_type="Running",
):
    total_time = ET.Element("TotalTimeSeconds")
    total_time.text = _format_tcx_seconds(total_time_seconds)
    lap_element.append(total_time)
    distance = ET.Element("DistanceMeters")
    distance.text = _format_tcx_seconds(distance_meters)
    lap_element.append(distance)
    activity_calories = ET.Element("Calories")
    activity_calories.text = str(max(0, round(float(calories or 0))))
    lap_element.append(activity_calories)
    _append_lap_heart_rate(lap_element, average_heart_rate, maximum_heart_rate)
    intensity = ET.Element("Intensity")
    intensity.text = "Active"
    lap_element.append(intensity)
    _append_lap_cadence(lap_element, average_cadence, sport_type)
    trigger = ET.Element("TriggerMethod")
    trigger.text = trigger_method or "Manual"
    lap_element.append(trigger)


def _build_cross_km_lap_specs(run_data):
    splits = run_data.get("crossKmPoints") or []
    if not splits:
        return None
    splits = sorted(splits, key=lambda item: item.get("kmNO", 0))
    total_distance = float(run_data.get("distance") or 0)
    total_duration = float(run_data.get("duration") or 0)
    full_km_count = min(int(total_distance // FULL_KM_LAP_METERS), len(splits))
    if full_km_count == 0:
        return None

    prev_dur = 0.0
    lap_specs = []
    for index, split in enumerate(splits[:full_km_count]):
        prev_split = splits[index - 1] if index > 0 else None
        lap_dur = _split_lap_duration_seconds(
            prev_dur, split, prev_split, total_duration
        )
        prev_dur += lap_dur
        lap_specs.append(
            {
                "total_time_seconds": lap_dur,
                "distance_meters": FULL_KM_LAP_METERS,
                "average_heart_rate": _split_heart_rate(split),
                "maximum_heart_rate": _split_max_heart_rate(split),
                "average_cadence": _average_cadence(split),
                "maximum_cadence": _maximum_cadence(split),
                "calories": _split_calories(split),
            }
        )

    remainder_distance = total_distance - full_km_count * FULL_KM_LAP_METERS
    partial_time = _partial_lap_seconds(total_duration, prev_dur, None)
    if remainder_distance > MIN_REMAINDER_LAP_METERS and partial_time > 1.0:
        partial_split = splits[full_km_count] if len(splits) > full_km_count else None
        if partial_split is not None:
            partial_time = _partial_lap_seconds(
                total_duration, prev_dur, partial_split
            )
        partial_time = min(partial_time, max(0.0, total_duration - prev_dur))
        if partial_time > 0:
            lap_specs.append(
                {
                    "total_time_seconds": partial_time,
                    "distance_meters": remainder_distance,
                    "average_heart_rate": (
                        _split_heart_rate(partial_split) if partial_split else None
                    ),
                    "maximum_heart_rate": (
                        _split_max_heart_rate(partial_split)
                        if partial_split
                        else None
                    ),
                    "average_cadence": (
                        _average_cadence(partial_split) if partial_split else None
                    ),
                    "maximum_cadence": (
                        _maximum_cadence(partial_split) if partial_split else None
                    ),
                    "calories": (
                        _split_calories(partial_split) if partial_split else None
                    ),
                }
            )

    lap_specs[0]["start_timestamp_ds"] = 0
    for index in range(1, len(lap_specs)):
        prev_split = splits[min(index - 1, len(splits) - 1)]
        lap_specs[index]["start_timestamp_ds"] = _cross_km_timestamp_to_deciseconds(
            prev_split.get("timestamp"),
            total_duration,
            prev_split.get("totalDuration"),
        )
    lap_specs[-1]["distance_meters"] += total_distance - sum(
        spec["distance_meters"] for spec in lap_specs
    )
    lap_specs[-1]["total_time_seconds"] += total_duration - sum(
        spec["total_time_seconds"] for spec in lap_specs
    )
    return lap_specs


def _slice_points_for_lap(run_points_data, start_ds, end_ds):
    start_ds = int(start_ds or 0)
    end_bound = float("inf") if end_ds is None else int(end_ds)
    return [
        point
        for point in run_points_data
        if start_ds <= int(point.get("timestamp") or 0) < end_bound
    ]


def _lap_end_timestamp_ds(lap_specs, lap_index):
    if lap_index + 1 < len(lap_specs):
        return lap_specs[lap_index + 1].get("start_timestamp_ds")
    return None


def parse_points_to_tcx(
    run_data,
    run_points_data,
    sport_type,
):
    """
    Convert run points data to TCX format.

    Args:
        run_points_data (list of dict): A list of run data points.

    Returns:
        minidom.Document: TCX XML document.
    """

    start_time_ms = run_data.get("startTime")
    fit_start_time = datetime.fromtimestamp(start_time_ms // 1000, tz=UTC).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    time_base_ms = _tcx_time_base_ms(start_time_ms, run_points_data)
    activity_duration = float(run_data.get("duration") or 0)
    hr_series = _normalize_hr_series(
        _decode_activity_hr_series(run_data),
        start_time_ms,
        activity_duration,
    )
    lap_specs = _build_cross_km_lap_specs(run_data)
    _fill_lap_specs_hr_from_stream(lap_specs, hr_series)
    calorie = run_data.get("calorie")
    lap_calories = _distribute_lap_calories(calorie, lap_specs or [])
    if lap_specs and any(spec.get("calories") is not None for spec in lap_specs):
        known_calories = sum(
            spec["calories"] for spec in lap_specs if spec.get("calories") is not None
        )
        missing_specs = [
            spec for spec in lap_specs if spec.get("calories") is None
        ]
        missing_calories = _distribute_lap_calories(
            max(0, round(float(calorie or 0)) - known_calories), missing_specs
        )
        missing_index = 0
        lap_calories = []
        for spec in lap_specs:
            if spec.get("calories") is not None:
                lap_calories.append(spec["calories"])
            else:
                lap_calories.append(missing_calories[missing_index])
                missing_index += 1
    for point in run_points_data:
        if point.get("hr"):
            continue
        point_hr = _resolve_point_hr(
            point, hr_series, start_time_ms, activity_duration
        )
        if point_hr:
            point["hr"] = point_hr

    training_center_database = ET.Element(
        "TrainingCenterDatabase",
        {
            "xmlns": "http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2",
            "xmlns:ns5": "http://www.garmin.com/xmlschemas/ActivityGoals/v1",
            "xmlns:ns3": "http://www.garmin.com/xmlschemas/ActivityExtension/v2",
            "xmlns:ns2": "http://www.garmin.com/xmlschemas/UserProfile/v2",
            "xmlns:xsi": "http://www.w3.org/2001/XMLSchema-instance",
            "xmlns:ns4": "http://www.garmin.com/xmlschemas/ProfileExtension/v1",
            "xsi:schemaLocation": "http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2 http://www.garmin.com/xmlschemas/TrainingCenterDatabasev2.xsd",
        },
    )
    ET.ElementTree(training_center_database)
    activities = ET.Element("Activities")
    training_center_database.append(activities)
    activity = ET.Element("Activity", {"Sport": sport_type})
    activities.append(activity)
    activity_id = ET.Element("Id")
    activity_id.text = fit_start_time
    activity.append(activity_id)

    if not lap_specs:
        activity_lap = ET.Element("Lap", {"StartTime": fit_start_time})
        activity.append(activity_lap)
        lap_avg_hr = _positive_metric(
            (run_data.get("heartRate") or {}).get("averageHeartRate")
        )
        if lap_avg_hr is None:
            lap_avg_hr = _average_hr_whole_series(hr_series)
        _append_tcx_lap_metrics(
            activity_lap,
            total_time_seconds=run_data.get("duration"),
            distance_meters=run_data.get("distance"),
            calories=calorie,
            average_cadence=_average_cadence(run_data),
            average_heart_rate=lap_avg_hr,
            maximum_heart_rate=(run_data.get("heartRate") or {}).get(
                "maxHeartRate"
            ),
            sport_type=sport_type,
        )
        _append_tcx_track(
            activity_lap,
            run_points_data,
            time_base_ms,
            sport_type=sport_type,
            activity_distance=run_data.get("distance"),
        )
        if sport_type != "Biking":
            point_average, point_maximum = _point_cadence_stats(run_points_data)
            _append_lap_cadence_extensions(
                activity_lap,
                _average_cadence(run_data) or point_average,
                _maximum_cadence(run_data) or point_maximum,
            )
    else:
        for index, spec in enumerate(lap_specs):
            start_ds = spec.get("start_timestamp_ds") or 0
            end_ds = _lap_end_timestamp_ds(lap_specs, index)
            lap_start_iso = _tcx_point_time_iso(time_base_ms, start_ds)
            activity_lap = ET.Element("Lap", {"StartTime": lap_start_iso})
            activity.append(activity_lap)
            lap_points = _slice_points_for_lap(run_points_data, start_ds, end_ds)
            point_average, point_maximum = _point_cadence_stats(lap_points)
            average_cadence = spec.get("average_cadence") or point_average
            maximum_cadence = spec.get("maximum_cadence") or point_maximum
            _append_tcx_lap_metrics(
                activity_lap,
                total_time_seconds=spec["total_time_seconds"],
                distance_meters=spec["distance_meters"],
                average_heart_rate=spec.get("average_heart_rate"),
                maximum_heart_rate=spec.get("maximum_heart_rate"),
                average_cadence=average_cadence,
                calories=lap_calories[index],
                trigger_method="Distance",
                sport_type=sport_type,
            )
            distance_offset = sum(
                previous_spec["distance_meters"]
                for previous_spec in lap_specs[:index]
            )
            _append_tcx_track(
                activity_lap,
                lap_points,
                time_base_ms,
                sport_type=sport_type,
                distance_offset=distance_offset,
                activity_distance=spec["distance_meters"],
            )
            if sport_type != "Biking":
                _append_lap_cadence_extensions(
                    activity_lap, average_cadence, maximum_cadence
                )

    xml_str = minidom.parseString(ET.tostring(training_center_database))
    return xml_str


def find_nearest_hr(
    hr_data_list,
    target_time,
    start_time,
    threshold=HR_FRAME_THRESHOLD_IN_DECISECOND,
    activity_duration_seconds=0,
):
    """
    Find the nearest heart rate data point to the target time.
    if cannot found suitable HR data within the specified time frame (within 10 seconds by default), there will be no hr data return
    Args:
        heart_rate_data (list of dict): A list of heart rate data points, where each point is a dictionary
            containing at least "timestamp" and "beatsPerMinute" keys.
        target_time (float): The target timestamp for which to find the nearest heart rate data point. Please Note that the unit of target_time is decisecond(分秒),
            means 1/10 of a second ,this is very unusual!! so when we convert a target_time to second we need to divide by 10, and when we convert a target time to millisecond
            we need to times 100.
        start_time (float): The reference start time. the unit of start_time is normal millisecond timestamp
        threshold (float, optional): The maximum allowed time difference to consider a data point as the nearest.
            Default is HR_THRESHOLD, the unit is decisecond(分秒)

    Returns:
        int or None: The heart rate value of the nearest data point, or None if no suitable data point is found.
    """
    closest_element = None
    # init difference value
    min_difference = float("inf")
    if target_time > TIMESTAMP_THRESHOLD_IN_DECISECOND:
        # note that the unit of target_time is decisecond and the unit of start_time is normal millisecond
        target_time = target_time - start_time // 100

    for item in hr_data_list:
        timestamp = item.get("timestamp")
        if timestamp is None:
            continue
        if not isinstance(timestamp, (int, float)):
            timestamp = _series_timestamp_to_deciseconds(
                timestamp,
                activity_duration_seconds,
                start_time,
            )
        if timestamp is None:
            continue

        difference = abs(timestamp - target_time)

        if difference <= threshold and difference < min_difference:
            closest_element = item
            min_difference = difference

    if closest_element:
        hr = _hr_sample_value(closest_element)
        if hr is not None:
            return hr

    return None


def download_keep_gpx(gpx_data, keep_id):
    try:
        print(f"downloading keep_id {keep_id!s} gpx")
        file_path = os.path.join(GPX_FOLDER, str(keep_id) + ".gpx")
        with open(file_path, "w") as fb:
            fb.write(gpx_data)
        return file_path
    except Exception as e:  # noqa: BLE001
        print(f"Something wrong to download keep gpx {e!s}")
        print(f"wrong id {keep_id}")


def download_keep_tcx(tcx_data, keep_id):
    try:
        print(f"downloading keep_id {keep_id!s} tcx")
        file_path = os.path.join(TCX_FOLDER, str(keep_id) + ".tcx")
        with open(file_path, "w") as fb:
            fb.write(tcx_data)
        return file_path
    except Exception as e:  # noqa: BLE001
        print(f"Something wrong to download keep tcx {e!s}")
        print(f"wrong id {keep_id}")


def run_keep_sync(
    email,
    password,
    keep_sports_data_api,
    with_gpx=False,
    with_tcx=False,
):
    generator = Generator(SQL_FILE)
    old_tracks_ids = generator.get_old_tracks_ids()
    new_tracks = get_all_keep_tracks(
        email,
        password,
        old_tracks_ids,
        keep_sports_data_api,
        with_gpx,
        with_tcx,
    )
    generator.sync_from_app(new_tracks)

    activities_list = generator.load()
    with open(JSON_FILE, "w") as f:
        json.dump(activities_list, f)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("phone_number", help="keep login phone number")
    parser.add_argument("password", help="keep login password")
    parser.add_argument(
        "--sync-types",
        dest="sync_types",
        nargs="+",
        default=KEEP_SPORT_TYPES,
        help="sync sport types from keep, default is running, you can choose from running, hiking, cycling",
    )
    parser.add_argument(
        "--with-gpx",
        dest="with_gpx",
        action="store_true",
        help="get all keep data to gpx and download",
    )
    parser.add_argument(
        "--with-tcx",
        dest="with_tcx",
        action="store_true",
        help="get all keep data to tcx and download",
    )
    options = parser.parse_args()
    for _tpye in options.sync_types:
        assert (
            _tpye in KEEP_SPORT_TYPES
        ), f"{_tpye} are not supported type, please make sure that the type entered in the {KEEP_SPORT_TYPES}"
    run_keep_sync(
        options.phone_number,
        options.password,
        options.sync_types,
        options.with_gpx,
        options.with_tcx,
    )
