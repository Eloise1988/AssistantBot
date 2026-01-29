from __future__ import annotations

import os
import requests
from dataclasses import dataclass


@dataclass
class FitbitClient:
    access_token: str

    def _get(self, url: str, params: dict | None = None) -> dict:
        r = requests.get(
            url,
            headers={"Authorization": f"Bearer {self.access_token}"},
            params=params,
            timeout=30,
        )
        r.raise_for_status()
        return r.json()

    def get_steps(self, date_yyyy_mm_dd: str) -> int | None:
        # activities/steps for the day
        data = self._get(f"https://api.fitbit.com/1/user/-/activities/steps/date/{date_yyyy_mm_dd}/1d.json")
        # returns {"activities-steps":[{"dateTime":"2026-01-06","value":"1234"}]}
        try:
            return int(data["activities-steps"][0]["value"])
        except Exception:
            return None

    def get_resting_hr_and_zones(self, date_yyyy_mm_dd: str) -> dict:
        # "activities/heart/date/<date>/1d.json" includes restingHeartRate + zones for the day
        data = self._get(f"https://api.fitbit.com/1/user/-/activities/heart/date/{date_yyyy_mm_dd}/1d.json")
        return data

    def get_sleep(self, date_yyyy_mm_dd: str) -> dict:
        # Sleep log for date; stages include deep/rem/light/wake depending on device + data availability
        data = self._get(f"https://api.fitbit.com/1.2/user/-/sleep/date/{date_yyyy_mm_dd}.json")
        return data

    def get_hrv(self, date_yyyy_mm_dd: str) -> dict:
        # HRV endpoint exists but access/scopes can vary by account/scopes.
        # Keep as raw and parse what you get.
        data = self._get(f"https://api.fitbit.com/1/user/-/hrv/date/{date_yyyy_mm_dd}.json")
        return data


def build_fitbit_from_env() -> FitbitClient | None:
    tok = os.getenv("FITBIT_ACCESS_TOKEN")
    if not tok:
        return None
    return FitbitClient(access_token=tok)
