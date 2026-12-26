import requests
import logging
from typing import Dict, Any, List
from pathlib import Path
import re
from datetime import datetime, timezone
import yaml
from .base_skill import BaseSkill
from lib.private_overrides import private_override

class NOAAWeatherSkill(BaseSkill):
    """
    Skill to fetch weather forecasts from NOAA/NWS.
    Supports configured activity keywords.
    """
    
    BASE_URL = "https://api.weather.gov"
    
    def __init__(self, lat: float, lon: float, email: str, trigger_keywords: List[str]):
        super().__init__(name="noaa_weather", priority="P1")
        self.lat = lat
        self.lon = lon
        self.email = email
        self.trigger_keywords = trigger_keywords

    @property
    def compare_fields(self) -> List[str]:
        # Weather is always changing, but we only care about the short-term forecast
        return ["today_forecast"]

    def _get_forecast_url(self) -> str:
        """Step 1 of NOAA API: Get the forecast URL for coordinates."""
        headers = {"User-Agent": f"(Artha Personal OS, {self.email})"}
        url = f"{self.BASE_URL}/points/{self.lat},{self.lon}"
        try:
            response = requests.get(url, headers=headers, timeout=10)
            response.raise_for_status()
            return response.json().get("properties", {}).get("forecast")
        except Exception as e:
            logging.error(f"NOAA Step 1 failed: {e}")
            return ""

    def pull(self) -> Dict[str, Any]:
        """Step 2: Fetch the actual forecast."""
        forecast_url = self._get_forecast_url()
        if not forecast_url:
            raise Exception("Could not retrieve forecast URL from NOAA")
            
        headers = {"User-Agent": f"(Artha Personal OS, {self.email})"}
        response = requests.get(forecast_url, headers=headers, timeout=10)
        response.raise_for_status()
        return response.json()

    def parse(self, raw_data: Dict[str, Any]) -> Dict[str, Any]:
        """Extract relevant forecast periods."""
        periods = raw_data.get("properties", {}).get("periods", [])
        if not periods:
            return {"status": "no_data"}
            
        # Extract first 3 periods (Today, Tonight, Tomorrow)
        forecast_summary = []
        for p in periods[:3]:
            temperature = p.get("temperature")
            unit = p.get("temperatureUnit")
            units = str(private_override("units", "metric") or "metric").strip().lower() or "metric"
            if units == "metric" and isinstance(temperature, (int, float)) and unit == "F":
                temperature = round((temperature - 32) * 5 / 9, 1)
                unit = "C"
            forecast_summary.append({
                "name": p.get("name"),
                "temperature": f"{temperature} {unit}",
                "summary": p.get("shortForecast"),
                "detailed": p.get("detailedForecast")
            })
            
        return {
            "today_forecast": forecast_summary[0].get("summary") if forecast_summary else "unknown",
            "periods": forecast_summary,
            "is_friday": datetime.now(timezone.utc).weekday() == 4
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "lat": self.lat,
            "lon": self.lon,
            "keywords": self.trigger_keywords
        }

def get_skill(artha_dir: Path) -> NOAAWeatherSkill:
    # Load lat/lon/email from user profile
    import sys as _sys
    _sys.path.insert(0, str(artha_dir / "scripts"))
    try:
        from profile_loader import get as _pget, has_profile as _has_profile
        if _has_profile():
            email = _pget("family.primary_user.emails.gmail", "artha@example.com")
            lat = float(_pget("location.lat", 0.0))
            lon = float(_pget("location.lon", 0.0))
        else:
            email = "artha@example.com"
            lat, lon = 0.0, 0.0  # populate location.lat / location.lon in user_profile.yaml
    except Exception:
        email = "artha@example.com"
        lat, lon = 0.0, 0.0  # populate location.lat / location.lon in user_profile.yaml

    keywords = private_override("weather_activity_keywords", [])
    if not isinstance(keywords, list) or not keywords:
        keywords = []
        skills_cfg = artha_dir / "config" / "skills.yaml"
        if skills_cfg.exists():
            with skills_cfg.open(encoding="utf-8") as fh:
                cfg = yaml.safe_load(fh) or {}
            if isinstance(cfg, dict):
                skills = cfg.get("skills")
                if isinstance(skills, dict) and isinstance(skills.get("noaa_weather"), dict):
                    configured = skills["noaa_weather"].get("trigger_keywords", [])
                    if isinstance(configured, list):
                        keywords = configured

    if lat == 0.0 and lon == 0.0:
        raise ValueError(
            "NOAA weather skill not configured: set location.lat and location.lon "
            "in user_profile.yaml with your coordinates (e.g. lat: 0.0, lon: 0.0)"
        )

    return NOAAWeatherSkill(lat=lat, lon=lon, email=email, trigger_keywords=keywords)
