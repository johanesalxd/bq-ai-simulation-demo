"""Deterministic synthetic data & PDF generator for the Coralis Island Resort pack."""

from __future__ import annotations

import csv
import hashlib
import math
import random
import textwrap
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from bqsim.pdf import build_pdf_bytes

MARKETS: tuple[tuple[str, float, float], ...] = (
    ("SG", 0.40, 55.0),
    ("CN", 0.20, 85.0),
    ("ID", 0.16, 70.0),
    ("MY", 0.14, 60.0),
    ("AU", 0.10, 95.0),
)
CHANNELS: tuple[tuple[str, float], ...] = (
    ("direct", 0.35),
    ("ota", 0.30),
    ("social_search", 0.22),
    ("influencer", 0.13),
)
TIER_INDEX: dict[str, int] = {
    "NONE": 0,
    "COMMUNITY": 1,
    "SILVER": 2,
    "GOLD": 3,
    "PLATINUM": 4,
}
DOW_MULT: tuple[float, ...] = (0.88, 0.89, 0.90, 0.92, 1.10, 1.35, 1.25)

# Non-overlapping fictional precincts clustered around open water (1.55N, 104.95E)
PRECINCTS: tuple[dict[str, Any], ...] = (
    {
        "precinct_id": "P1",
        "precinct_name": "Coral Cove Beach",
        "precinct_type": "beach",
        "centroid_lat": 1.5440,
        "centroid_lon": 104.9460,
        "entry_lat": 1.5429,
        "entry_lon": 104.9468,
        "capacity_daily": 18000,
        "base_visitors": 9000.0,
    },
    {
        "precinct_id": "P2",
        "precinct_name": "Lagoon Festival Grounds",
        "precinct_type": "events",
        "centroid_lat": 1.5520,
        "centroid_lon": 104.9520,
        "entry_lat": 1.5508,
        "entry_lon": 104.9525,
        "capacity_daily": 15000,
        "base_visitors": 6000.0,
    },
    {
        "precinct_id": "P3",
        "precinct_name": "Harbourfront Village",
        "precinct_type": "dining_retail",
        "centroid_lat": 1.5440,
        "centroid_lon": 104.9570,
        "entry_lat": 1.5430,
        "entry_lon": 104.9562,
        "capacity_daily": 16000,
        "base_visitors": 7000.0,
    },
    {
        "precinct_id": "P4",
        "precinct_name": "Canopy Rainforest Park",
        "precinct_type": "nature",
        "centroid_lat": 1.5600,
        "centroid_lon": 104.9450,
        "entry_lat": 1.5588,
        "entry_lon": 104.9458,
        "capacity_daily": 9000,
        "base_visitors": 3500.0,
    },
    {
        "precinct_id": "P5",
        "precinct_name": "Serenity Wellness Quarter",
        "precinct_type": "wellness",
        "centroid_lat": 1.5600,
        "centroid_lon": 104.9580,
        "entry_lat": 1.5589,
        "entry_lon": 104.9572,
        "capacity_daily": 7000,
        "base_visitors": 2500.0,
    },
    {
        "precinct_id": "P6",
        "precinct_name": "Ferry Gateway Plaza",
        "precinct_type": "transit",
        "centroid_lat": 1.5360,
        "centroid_lon": 104.9520,
        "entry_lat": 1.5348,
        "entry_lon": 104.9520,
        "capacity_daily": 14000,
        "base_visitors": 5000.0,
    },
)

SG_HOLIDAYS: frozenset[str] = frozenset(
    {
        "2024-12-25",
        "2025-01-01",
        "2025-01-29",
        "2025-01-30",
        "2025-03-31",
        "2025-04-18",
        "2025-05-01",
        "2025-05-12",
        "2025-06-07",
        "2025-08-09",
        "2025-10-20",
        "2025-12-25",
        "2026-01-01",
        "2026-02-17",
        "2026-02-18",
        "2026-03-21",
        "2026-04-03",
        "2026-05-01",
        "2026-05-27",
        "2026-05-31",
        "2026-08-09",
        "2026-08-10",
        "2026-11-08",
        "2026-11-09",
    }
)

FLAGSHIP_WINDOWS: tuple[tuple[str, int, str, str, str, str], ...] = (
    ("2025-06-06", 10, "Mid-Year Lagoon Music & Lights", "Aurora Skyways", "SG", "ota"),
    ("2025-12-12", 10, "Coralis Year-End Coastal Gala", "Tidewater Hotels Group", "SG", "direct"),
    ("2026-03-20", 7, "Equinox Bay Arts & Culinary Week", "Kestrel Beverage Co.", "AU", "direct"),
    ("2026-06-05", 10, "Coralis Creators Lagoon Summit", "Lumen Stream", "CN", "influencer"),
)

PARTNERS_PROPOSED: tuple[dict[str, Any], ...] = (
    {
        "campaign_id": "PROP-01",
        "campaign_name": "Aurora Fly-Stay Holiday Tie-In",
        "partner_name": "Aurora Skyways",
        "partner_tier": "GOLD",
        "campaign_type": "co_branded_package",
        "precinct_id": "P3",
        "origin_market": "AU",
        "channel": "direct",
        "start_date": "2026-12-10",
        "end_date": "2026-12-23",
        "marketing_budget_sgd": 140000,
        "partner_fee_sgd": 80000,
        "production_cost_sgd": 20000,
        "promo_discount_pct": 0.0,
        "is_flagship_event": False,
        "target_visitors": 28000,
        "risk_summary": (
            "Standard co-marketing flight-plus-dining bundle. Non-exclusive terms, "
            "14-day cancellation notice with zero penalty, standard safety coverage."
        ),
        "risk_details": [
            "Commercial Terms: Non-exclusive airline partner placement across P3 Harbourfront.",
            "Cancellation: Either party may cancel with 14 days written notice and zero fee.",
            "Operations: Existing transit capacity handles projected 2,000 incremental guests/day.",
            "Forecast Realism: Target 28,000 visitors aligns with historical Gold 14d benchmarks.",
        ],
    },
    {
        "campaign_id": "PROP-02",
        "campaign_name": "Kestrel Island Refreshment Fest",
        "partner_name": "Kestrel Beverage Co.",
        "partner_tier": "GOLD",
        "campaign_type": "sponsorship",
        "precinct_id": "P3",
        "origin_market": "SG",
        "channel": "ota",
        "start_date": "2027-01-08",
        "end_date": "2027-01-21",
        "marketing_budget_sgd": 160000,
        "partner_fee_sgd": 120000,
        "production_cost_sgd": 45000,
        "promo_discount_pct": 5.0,
        "is_flagship_event": False,
        "target_visitors": 32000,
        "risk_summary": (
            "Clause 7.2 demands all-category F&B exclusivity across Coralis Island Resort, "
            "requiring removal of third-party dining and beverage concessions for 60 days."
        ),
        "risk_details": [
            "EXCLUSIVITY RISK: Partner demands all-category F&B exclusivity across all precincts.",
            "Tenant Conflict: Conflicts with 14 existing Harbourfront Village restaurant leases.",
            "Revenue Exposure: Displaces independent dining royalties worth SGD 420k per month.",
            "Mitigation Needed: Narrow scope to non-alcoholic craft beverage booths in P3 only.",
        ],
    },
    {
        "campaign_id": "PROP-03",
        "campaign_name": "Nimbus Tap-to-Dine Cashless Week",
        "partner_name": "Nimbus Pay",
        "partner_tier": "SILVER",
        "campaign_type": "fintech_promo",
        "precinct_id": "P3",
        "origin_market": "MY",
        "channel": "social_search",
        "start_date": "2027-02-05",
        "end_date": "2027-02-18",
        "marketing_budget_sgd": 110000,
        "partner_fee_sgd": 60000,
        "production_cost_sgd": 15000,
        "promo_discount_pct": 10.0,
        "is_flagship_event": False,
        "target_visitors": 22000,
        "risk_summary": (
            "Low-risk digital wallet rebate activation in Harbourfront Village. "
            "Rebate funded 70% by Nimbus Pay with standard merchant settlement SLAs."
        ),
        "risk_details": [
            "Commercial Terms: Non-exclusive POS signage; Nimbus Pay funds 70% of 10% rebate.",
            "Operations: Plug-and-play QR terminals at 28 participating dining merchants.",
            "Cancellation: Mutual 10-day termination clause with pro-rata fee refund.",
            (
                "Forecast Realism: 22,000 target visitors is conservative "
                "for February shoulder season."
            ),
        ],
    },
    {
        "campaign_id": "PROP-04",
        "campaign_name": "Lumen Monsoon Beach Drone Spectacle",
        "partner_name": "Lumen Stream",
        "partner_tier": "PLATINUM",
        "campaign_type": "flagship_activation",
        "precinct_id": "P1",
        "origin_market": "CN",
        "channel": "influencer",
        "start_date": "2026-12-18",
        "end_date": "2026-12-27",
        "marketing_budget_sgd": 320000,
        "partner_fee_sgd": 250000,
        "production_cost_sgd": 480000,
        "promo_discount_pct": 0.0,
        "is_flagship_event": True,
        "target_visitors": 75000,
        "risk_summary": (
            "Proposes a December monsoon beach drone show at Coral Cove requiring 3,000-person "
            "crowd control per evening during peak Northeast Monsoon wind and squall risk."
        ),
        "risk_details": [
            "WEATHER & SAFETY RISK: December monsoon beach drone show faces high rain/wind scrub.",
            "Crowd Control: Requires 3,000-person crowd control barriers and marshals on sand.",
            "Historical Penalty: Beach campaigns during Nov-Jan monsoon suffer -0.25 ROI drag.",
            (
                "Mitigation Needed: Relocate to covered Lagoon amphitheater "
                "or shift to March dry window."
            ),
        ],
    },
    {
        "campaign_id": "PROP-05",
        "campaign_name": "Orbit Eco-Shuttle Mega Pass",
        "partner_name": "Orbit Mobility",
        "partner_tier": "COMMUNITY",
        "campaign_type": "transit_promo",
        "precinct_id": "P6",
        "origin_market": "ID",
        "channel": "social_search",
        "start_date": "2027-01-15",
        "end_date": "2027-02-14",
        "marketing_budget_sgd": 80000,
        "partner_fee_sgd": 40000,
        "production_cost_sgd": 10000,
        "promo_discount_pct": 20.0,
        "is_flagship_event": False,
        "target_visitors": 250000,
        "risk_summary": (
            "Unrealistic KPI claim: promises 250,000 incremental visitors on an SGD 80,000 "
            "(SGD 80k) marketing budget with a 20% discount across P6 Ferry Gateway."
        ),
        "risk_details": [
            (
                "KPI CREDIBILITY RISK: Promises 250,000 visitors on an SGD 80k "
                "budget (SGD 0.32/guest)."
            ),
            "Capacity Mismatch: Implies +8,064/day on a transit plaza with 14,000 daily capacity.",
            "Margin Drag: 20% blanket discount erodes per-visitor yield without tier uplift.",
            (
                "Mitigation Needed: Reset target to 15,000-20,000 riders and tie "
                "fee to verified scans."
            ),
        ],
    },
    {
        "campaign_id": "PROP-06",
        "campaign_name": "Tidewater Sanctuary Retreat Bundle",
        "partner_name": "Tidewater Hotels Group",
        "partner_tier": "SILVER",
        "campaign_type": "wellness_retreat",
        "precinct_id": "P5",
        "origin_market": "AU",
        "channel": "ota",
        "start_date": "2027-03-01",
        "end_date": "2027-03-14",
        "marketing_budget_sgd": 130000,
        "partner_fee_sgd": 95000,
        "production_cost_sgd": 25000,
        "promo_discount_pct": 15.0,
        "is_flagship_event": False,
        "target_visitors": 18000,
        "risk_summary": (
            "Contract Section 9.4 includes a 60% early-cancellation penalty on combined "
            "partner fees and production commitments if triggered within 45 days of launch."
        ),
        "risk_details": [
            "PENALTY CLAUSE RISK: Includes a 60% early-cancellation penalty (SGD 72k+ exposure).",
            "Lock-In: Penalty triggers even for force-majeure ferry disruptions or haze alerts.",
            "Margin Note: 15% promo discount slightly trims wellness quarter ADR.",
            (
                "Mitigation Needed: Cap termination liability at documented sunk "
                "production costs <= 15%."
            ),
        ],
    },
)

HISTORICAL_SPONSORS: tuple[str, ...] = (
    "Aurora Skyways",
    "Nimbus Pay",
    "Kestrel Beverage Co.",
    "Lumen Stream",
    "Tidewater Hotels Group",
    "Orbit Mobility",
    "Pelagic Gear Works",
    "Solstice Botanicals",
    "Meridian Roasters",
    "Vanguard Sound Lab",
    "Zephyr Marine Club",
    "Boreal Wellness Guild",
)

MARKET_CHANNEL_BONUS: dict[tuple[str, str], float] = {
    ("CN", "influencer"): 0.30,
    ("AU", "direct"): 0.25,
    ("SG", "ota"): 0.15,
    ("ID", "social_search"): 0.15,
    ("SG", "direct"): 0.10,
    ("AU", "social_search"): -0.15,
    ("MY", "influencer"): -0.10,
}


def _gauss(rng: random.Random, mu: float = 0.0, sigma: float = 1.0) -> float:
    """Portable Box-Muller Gaussian sample using rng.random() only."""
    u1 = max(rng.random(), 1e-12)
    u2 = rng.random()
    z = math.sqrt(-2.0 * math.log(u1)) * math.cos(2.0 * math.pi * u2)
    return mu + sigma * z


def _rand_choice(rng: random.Random, items: tuple[Any, ...]) -> Any:
    return items[int(rng.random() * len(items))]


def _polygon_wkt(clat: float, clon: float, radius_deg: float = 0.0036, n: int = 8) -> str:
    pts: list[str] = []
    for k in range(n + 1):
        ang = 2.0 * math.pi * (k % n) / n
        lon = clon + radius_deg * math.cos(ang)
        lat = clat + radius_deg * math.sin(ang)
        pts.append(f"{lon:.6f} {lat:.6f}")
    return f"POLYGON(({', '.join(pts)}))"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _write_csv(path: Path, header: list[str], rows: list[list[Any]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def generate(out_dir: Path, seed: int = 42, end_date: str = "2026-11-30") -> dict[str, Any]:
    """Generate deterministic Coralis Island Resort CSVs and 6 proposal PDFs."""
    out = Path(out_dir)
    docs_dir = out / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)

    end_dt = date.fromisoformat(end_date)
    num_days = 730
    start_dt = end_dt - timedelta(days=num_days - 1)
    dates = [start_dt + timedelta(days=i) for i in range(num_days)]
    date_strs = [d.isoformat() for d in dates]
    date_to_idx = {ds: i for i, ds in enumerate(date_strs)}

    precinct_ids = [p["precinct_id"] for p in PRECINCTS]
    precinct_by_id = {p["precinct_id"]: p for p in PRECINCTS}

    # 1. precincts_geo.csv
    precinct_rows: list[list[Any]] = []
    for p in PRECINCTS:
        precinct_rows.append(
            [
                p["precinct_id"],
                p["precinct_name"],
                p["precinct_type"],
                f"{p['centroid_lat']:.6f}",
                f"{p['centroid_lon']:.6f}",
                f"{p['entry_lat']:.6f}",
                f"{p['entry_lon']:.6f}",
                _polygon_wkt(p["centroid_lat"], p["centroid_lon"]),
                p["capacity_daily"],
            ]
        )
    _write_csv(
        out / "precincts_geo.csv",
        [
            "precinct_id",
            "precinct_name",
            "precinct_type",
            "centroid_lat",
            "centroid_lon",
            "entry_lat",
            "entry_lon",
            "boundary_wkt",
            "capacity_daily",
        ],
        precinct_rows,
    )

    # 2. Schedule 4 flagship + 216 completed campaigns (non-overlapping per precinct-day)
    occupied: dict[str, set[int]] = {pid: set() for pid in precinct_ids}
    pd_campaign: dict[tuple[int, str], dict[str, Any]] = {}
    flagship_days: set[int] = set()
    campaign_rows: list[list[Any]] = []
    completed_meta: list[dict[str, Any]] = []

    def _compute_roi(
        *,
        tier_idx: int,
        is_flagship: bool,
        market: str,
        channel: str,
        dur: int,
        disc: float,
        budget: float,
        precinct_id: str,
        start_month: int,
    ) -> float:
        mc_bonus = MARKET_CHANNEL_BONUS.get((market, channel), 0.0)
        beach_monsoon = 1.0 if (precinct_id == "P1" and start_month in (11, 12, 1)) else 0.0
        val = (
            -0.20
            + 0.25 * tier_idx
            + 0.35 * (1.0 if is_flagship else 0.0)
            + mc_bonus
            + 0.30 * math.exp(-(((dur - 14.0) / 7.0) ** 2))
            - 0.03 * max(0.0, disc - 10.0)
            - 0.15 * math.log(budget / 120000.0)
            - 0.25 * beach_monsoon
            + _gauss(rng, 0.0, 0.18)
        )
        return round(val, 4)

    for idx, (s_str, dur, cname, partner, mkt, ch) in enumerate(FLAGSHIP_WINDOWS, start=1):
        cid = f"CAMP-{idx:03d}"
        s_idx = date_to_idx[s_str]
        e_idx = s_idx + dur - 1
        budget = 420000.0 + 30000.0 * idx
        fee = 800000.0
        prod = 2600000.0
        disc = 10.0
        roi = _compute_roi(
            tier_idx=4,
            is_flagship=True,
            market=mkt,
            channel=ch,
            dur=dur,
            disc=disc,
            budget=budget,
            precinct_id="P2",
            start_month=dates[s_idx].month,
        )
        c_obj = {
            "campaign_id": cid,
            "partner_tier": "PLATINUM",
            "daily_budget_per_precinct": budget / dur / len(PRECINCTS),
            "is_flagship": True,
            "precinct_id": "P2",
            "origin_market": mkt,
            "channel": ch,
            "start_date": s_str,
            "end_date": date_strs[e_idx],
        }
        completed_meta.append(c_obj)
        for d_i in range(s_idx, e_idx + 1):
            flagship_days.add(d_i)
            for pid in precinct_ids:
                occupied[pid].add(d_i)
                pd_campaign[(d_i, pid)] = c_obj
        campaign_rows.append(
            [
                cid,
                cname,
                partner,
                "PLATINUM",
                "flagship_festival",
                "P2",
                mkt,
                ch,
                s_str,
                date_strs[e_idx],
                f"{budget:.2f}",
                f"{fee:.2f}",
                f"{prod:.2f}",
                f"{disc:.1f}",
                "true",
                int(round(dur * 18000)),
                f"{roi:.4f}",
                "completed",
            ]
        )

    non_flagship_tiers = ("COMMUNITY", "SILVER", "GOLD", "PLATINUM")
    camp_types = ("co_branded_package", "sponsorship", "digital_push", "seasonal_event")
    disc_choices = (0.0, 5.0, 10.0, 15.0, 20.0)
    for num in range(5, 221):
        cid = f"CAMP-{num:03d}"
        placed = False
        for _attempt in range(250):
            pid = _rand_choice(rng, tuple(precinct_ids))
            dur = 7 + int(rng.random() * 15)  # 7..21 days
            s_idx = int(rng.random() * (num_days - dur))
            span = range(s_idx, s_idx + dur)
            if any(d_i in occupied[pid] for d_i in span):
                continue
            placed = True
            break
        if not placed:
            # Deterministic fallback scan for any open 5-day slot
            for pid in precinct_ids:
                for s_idx in range(num_days - 5):
                    span = range(s_idx, s_idx + 5)
                    if not any(d_i in occupied[pid] for d_i in span):
                        dur = 5
                        placed = True
                        break
                if placed:
                    break
        if not placed:
            raise RuntimeError("Unable to place 220 non-overlapping completed campaigns")

        tier = _rand_choice(rng, non_flagship_tiers)
        tier_idx = TIER_INDEX[tier]
        mkt = _rand_choice(rng, MARKETS)[0]
        ch = _rand_choice(rng, CHANNELS)[0]
        partner = _rand_choice(rng, HISTORICAL_SPONSORS)
        ctype = _rand_choice(rng, camp_types)
        budget = round(40000.0 + 260000.0 * rng.random(), 2)
        fee = round(budget * (0.35 + 0.25 * rng.random()), 2)
        prod = round(budget * (0.10 + 0.20 * rng.random()), 2)
        disc = _rand_choice(rng, disc_choices)
        e_idx = s_idx + dur - 1
        roi = _compute_roi(
            tier_idx=tier_idx,
            is_flagship=False,
            market=mkt,
            channel=ch,
            dur=dur,
            disc=disc,
            budget=budget,
            precinct_id=pid,
            start_month=dates[s_idx].month,
        )
        c_obj = {
            "campaign_id": cid,
            "partner_tier": tier,
            "daily_budget_per_precinct": budget / dur,
            "is_flagship": False,
            "precinct_id": pid,
            "origin_market": mkt,
            "channel": ch,
            "start_date": date_strs[s_idx],
            "end_date": date_strs[e_idx],
        }
        completed_meta.append(c_obj)
        for d_i in range(s_idx, e_idx + 1):
            occupied[pid].add(d_i)
            pd_campaign[(d_i, pid)] = c_obj
        campaign_rows.append(
            [
                cid,
                f"{partner.split()[0]} {pid} {ctype.replace('_', ' ').title()}",
                partner,
                tier,
                ctype,
                pid,
                mkt,
                ch,
                date_strs[s_idx],
                date_strs[e_idx],
                f"{budget:.2f}",
                f"{fee:.2f}",
                f"{prod:.2f}",
                f"{disc:.1f}",
                "false",
                int(round(dur * (600 + 350 * tier_idx))),
                f"{roi:.4f}",
                "completed",
            ]
        )

    for prop in PARTNERS_PROPOSED:
        campaign_rows.append(
            [
                prop["campaign_id"],
                prop["campaign_name"],
                prop["partner_name"],
                prop["partner_tier"],
                prop["campaign_type"],
                prop["precinct_id"],
                prop["origin_market"],
                prop["channel"],
                prop["start_date"],
                prop["end_date"],
                f"{prop['marketing_budget_sgd']:.2f}",
                f"{prop['partner_fee_sgd']:.2f}",
                f"{prop['production_cost_sgd']:.2f}",
                f"{prop['promo_discount_pct']:.1f}",
                "true" if prop["is_flagship_event"] else "false",
                prop["target_visitors"],
                "",
                "proposed",
            ]
        )

    _write_csv(
        out / "campaigns.csv",
        [
            "campaign_id",
            "campaign_name",
            "partner_name",
            "partner_tier",
            "campaign_type",
            "precinct_id",
            "origin_market",
            "channel",
            "start_date",
            "end_date",
            "marketing_budget_sgd",
            "partner_fee_sgd",
            "production_cost_sgd",
            "promo_discount_pct",
            "is_flagship_event",
            "target_visitors",
            "roi_actual",
            "status",
        ],
        campaign_rows,
    )

    # 3. Independent weekly BAU spend + independent promo calendar + daily_performance.csv
    bau_weekly: dict[tuple[int, str], float] = {
        (w, pid): 2000.0 + 6000.0 * rng.random()
        for w in range((num_days // 7) + 2)
        for pid in precinct_ids
    }
    promo_grid: dict[tuple[int, str], float] = {
        (d_i, pid): 0.0 for d_i in range(num_days) for pid in precinct_ids
    }
    promo_levels = (10.0, 15.0, 20.0)
    for pid in precinct_ids:
        d_i = int(rng.random() * 14)
        while d_i < num_days:
            win = 5 + int(rng.random() * 6)
            lvl = _rand_choice(rng, promo_levels)
            for k in range(d_i, min(d_i + win, num_days)):
                promo_grid[(k, pid)] = lvl
            d_i += win + 12 + int(rng.random() * 18)

    # Resort-wide rain index per day (monsoon peak Nov-Jan)
    rain_by_day: list[float] = []
    for d in dates:
        doy = d.timetuple().tm_yday
        monsoon = 0.42 + 0.25 * math.cos(2.0 * math.pi * (doy - 355) / 365.0)
        rain = min(1.0, max(0.0, monsoon + _gauss(rng, 0.0, 0.14)))
        rain_by_day.append(round(rain, 4))

    ar1_eps = {pid: 0.0 for pid in precinct_ids}
    perf_rows: list[list[Any]] = []

    for d_i, d in enumerate(dates):
        ds = date_strs[d_i]
        doy = d.timetuple().tm_yday
        dow_mult = DOW_MULT[d.weekday()]
        season_mult = 1.0 + 0.12 * math.sin(2.0 * math.pi * (doy - 80) / 365.0)
        trend_mult = 1.0 + 0.06 * d_i / 365.0
        hol_mult = 1.20 if ds in SG_HOLIDAYS else 1.0
        rain_val = rain_by_day[d_i]
        is_june_2026 = d.year == 2026 and d.month == 6
        is_p6_dip = ds in ("2026-10-17", "2026-10-18", "2026-10-19")
        is_p1_spike = ds == "2026-11-21"

        for p in PRECINCTS:
            pid = p["precinct_id"]
            ar1_eps[pid] = 0.5 * ar1_eps[pid] + _gauss(rng, 0.0, 0.05)
            ar1_mult = max(0.75, min(1.30, 1.0 + ar1_eps[pid]))

            camp = pd_campaign.get((d_i, pid))
            cid = camp["campaign_id"] if camp else ""
            tier = camp["partner_tier"] if camp else "NONE"
            tier_idx = TIER_INDEX[tier]
            is_flagship = d_i in flagship_days
            spend_pd = bau_weekly[(d_i // 7, pid)] + (
                camp["daily_budget_per_precinct"] if camp else 0.0
            )
            disc_pct = promo_grid[(d_i, pid)]

            visitors_pd = max(
                200.0,
                p["base_visitors"] * dow_mult * season_mult * trend_mult * hol_mult * ar1_mult
                + 0.042 * spend_pd
                + 180.0 * tier_idx
                + 35.0 * disc_pct
                + (1800.0 if is_flagship else 0.0)
                - 1500.0 * rain_val,
            )
            if pid == "P6" and is_p6_dip:
                visitors_pd *= 0.55
            elif pid == "P1" and is_p1_spike:
                visitors_pd *= 1.80

            for mkt, m_share, rpv in MARKETS:
                for ch, c_share in CHANNELS:
                    share = m_share * c_share
                    row_vis = max(1, int(round(visitors_pd * share)))
                    if is_june_2026:
                        if mkt == "CN" and ch == "influencer":
                            row_vis = int(round(row_vis * 2.2))
                        if tier == "PLATINUM" and pid == "P2":
                            row_vis = int(round(row_vis * 1.6))
                        if mkt == "AU" and ch == "social_search":
                            row_vis = max(1, int(round(row_vis * 0.7)))
                    row_spend = round(spend_pd * share, 2)
                    row_rev = round(row_vis * rpv * (1.0 - disc_pct / 200.0), 2)
                    perf_rows.append(
                        [
                            ds,
                            pid,
                            mkt,
                            ch,
                            cid,
                            tier,
                            row_vis,
                            f"{row_rev:.2f}",
                            f"{row_spend:.2f}",
                            f"{disc_pct:.1f}",
                            "true" if is_flagship else "false",
                            f"{rain_val:.4f}",
                        ]
                    )

    _write_csv(
        out / "daily_performance.csv",
        [
            "date",
            "precinct_id",
            "origin_market",
            "channel",
            "campaign_id",
            "partner_tier",
            "visitors",
            "revenue_sgd",
            "marketing_spend_sgd",
            "promo_discount_pct",
            "is_flagship_event",
            "rain_index",
        ],
        perf_rows,
    )

    # 4. customer_feedback.csv (220 multilingual rows: en 55%, zh 20%, ms 12%, id 13%)
    fb_rows = _generate_feedback(rng, precinct_ids, precinct_by_id, completed_meta, date_strs)
    _write_csv(
        out / "customer_feedback.csv",
        [
            "feedback_id",
            "source",
            "created_at",
            "precinct_id",
            "campaign_id",
            "origin_market",
            "language",
            "rating",
            "feedback_text",
            "lat",
            "lon",
        ],
        fb_rows,
    )

    # 5. campaign_docs.csv + 6 deterministic 2-page PDFs
    doc_rows: list[list[Any]] = []
    for idx, prop in enumerate(PARTNERS_PROPOSED, start=1):
        doc_id = f"DOC-{idx:02d}"
        fname = f"{prop['campaign_id']}.pdf"
        total_cost = (
            prop["marketing_budget_sgd"] + prop["partner_fee_sgd"] + prop["production_cost_sgd"]
        )
        summary_lines = textwrap.wrap(prop["risk_summary"], width=78)
        detail_lines: list[str] = []
        for dline in prop["risk_details"]:
            detail_lines.extend(textwrap.wrap(dline, width=78))
        pages: list[tuple[str, list[str]]] = [
            (
                f"{prop['campaign_id']}: {prop['campaign_name']} (Page 1/2)",
                [
                    f"Partner: {prop['partner_name']} | Tier: {prop['partner_tier']}",
                    (
                        f"Target Precinct: {prop['precinct_id']} | "
                        f"Market: {prop['origin_market']} | Channel: {prop['channel']}"
                    ),
                    f"Schedule: {prop['start_date']} to {prop['end_date']}",
                    f"Marketing Budget: SGD {prop['marketing_budget_sgd']:,}",
                    (
                        f"Partner Fee: SGD {prop['partner_fee_sgd']:,} | "
                        f"Production: SGD {prop['production_cost_sgd']:,}"
                    ),
                    (
                        f"Total Outlay: SGD {total_cost:,} | "
                        f"Discount: {prop['promo_discount_pct']:.0f}%"
                    ),
                    f"Target Incremental Visitors: {prop['target_visitors']:,}",
                    f"Flagship Event: {'Yes' if prop['is_flagship_event'] else 'No'}",
                    "",
                    "Executive Summary:",
                    *summary_lines,
                ],
            ),
            (
                f"{prop['campaign_id']}: Risk & Commercial Assessment (Page 2/2)",
                [
                    "Commercial, Operational & Compliance Review:",
                    "",
                    *detail_lines,
                    "",
                    f"Document Ref: {doc_id} | Coralis Island Resort Commercial Board",
                ],
            ),
        ]
        (docs_dir / fname).write_bytes(build_pdf_bytes(doc_id, pages))
        doc_rows.append([doc_id, prop["campaign_id"], "proposal", "en", fname])

    _write_csv(
        out / "campaign_docs.csv",
        ["doc_id", "campaign_id", "doc_type", "language", "file_name"],
        doc_rows,
    )

    hashes = {
        p.name: _sha256_file(p) for p in sorted(out.glob("*.csv")) + sorted(docs_dir.glob("*.pdf"))
    }
    return {
        "out_dir": str(out),
        "seed": seed,
        "end_date": end_date,
        "counts": {
            "precincts_geo": len(precinct_rows),
            "campaigns": len(campaign_rows),
            "daily_performance": len(perf_rows),
            "customer_feedback": len(fb_rows),
            "campaign_docs": len(doc_rows),
            "pdfs": len(doc_rows),
        },
        "sha256": hashes,
    }


def _generate_feedback(
    rng: random.Random,
    precinct_ids: list[str],
    precinct_by_id: dict[str, dict[str, Any]],
    completed_meta: list[dict[str, Any]],
    date_strs: list[str],
) -> list[list[Any]]:
    # Exact language quota across 220 rows: en=121 (55%), zh=44 (20%), ms=26 (12%), id=29 (13%)
    lang_pool = ["en"] * 121 + ["zh"] * 44 + ["ms"] * 26 + ["id"] * 29
    # Deterministic Fisher-Yates shuffle using rng.random()
    for i in range(len(lang_pool) - 1, 0, -1):
        j = int(rng.random() * (i + 1))
        lang_pool[i], lang_pool[j] = lang_pool[j], lang_pool[i]

    def _pop_lang(preferred: str | None = None) -> str:
        if preferred and preferred in lang_pool:
            lang_pool.remove(preferred)
            return preferred
        return lang_pool.pop()

    def _point_near(lat: float, lon: float, max_deg: float) -> tuple[float, float]:
        ang = 2.0 * math.pi * rng.random()
        r = max_deg * math.sqrt(rng.random())
        return round(lat + r * math.sin(ang), 6), round(lon + r * math.cos(ang), 6)

    def _coords(
        pid: str, *, near_entry: bool = False, mismatch: bool = False
    ) -> tuple[float, float]:
        geo_pid = pid
        if mismatch:
            others = [x for x in precinct_ids if x != pid]
            geo_pid = _rand_choice(rng, tuple(others))
        p = precinct_by_id[geo_pid]
        if near_entry and not mismatch:
            return _point_near(p["entry_lat"], p["entry_lon"], 0.0016)  # ~180m (< 250m)
        return _point_near(p["centroid_lat"], p["centroid_lon"], 0.0028)

    rows: list[list[Any]] = []
    fb_idx = 0

    def _add(
        *,
        source: str,
        dt_str: str,
        pid: str,
        cid: str,
        mkt: str,
        lang: str,
        rating: int,
        text: str,
        near_entry: bool = False,
        mismatch: bool = False,
    ) -> None:
        nonlocal fb_idx
        fb_idx += 1
        hr = 9 + (fb_idx % 12)
        mn = (fb_idx * 7) % 60
        lat, lon = _coords(pid, near_entry=near_entry, mismatch=mismatch)
        rows.append(
            [
                f"FB-{fb_idx:03d}",
                source,
                f"{dt_str}T{hr:02d}:{mn:02d}:00Z",
                pid,
                cid,
                mkt,
                lang,
                rating,
                text,
                f"{lat:.6f}",
                f"{lon:.6f}",
            ]
        )

    # 1. Planted: 18 ferry/shuttle queue complaints at P6 dated 2026-10-17..19
    p6_texts = {
        "en": "Waited over 50 minutes in the ferry dock and shuttle queue at Ferry Gateway Plaza.",
        "zh": "渡轮码头和接驳巴士排队超过50分钟，人流疏导明显不足。",
        "ms": "Beratur lebih 50 minit di terminal feri dan bas ulang-alik P6.",
        "id": "Antrean feri dan shuttle di P6 sangat lama, hampir satu jam menunggu.",
    }
    p6_dates = ("2026-10-17", "2026-10-18", "2026-10-19")
    for i in range(18):
        lang = _pop_lang("en" if i < 10 else None)
        mkt = {"zh": "CN", "ms": "MY", "id": "ID"}.get(lang, "SG")
        _add(
            source="crm_complaint" if i % 2 == 0 else "survey",
            dt_str=p6_dates[i % 3],
            pid="P6",
            cid="",
            mkt=mkt,
            lang=lang,
            rating=1 if i % 2 == 0 else 2,
            text=p6_texts[lang],
            near_entry=i < 5,
        )

    # 2. Planted: 10 crowding items at P2 during Jun 2026 festival (3 explicit safety/crush/barrier)
    safety_texts = (
        "Dangerous crowd crush near the main lagoon stage barrier; emergency exit was blocked.",
        "Overcrowded perimeter with barrier failure risk and zero crowd marshals during finale.",
        "Severe crowd surge against the stage barrier caused safety panic among families.",
    )
    crowd_texts = {
        "en": "Very heavy queues around the Lagoon Festival food tents during peak evening hours.",
        "zh": "泻湖广场夜间演出区非常拥挤，入口排队时间较长。",
        "ms": "Kawasan festival sangat sesak pada waktu malam dan laluan agak sempit.",
        "id": "Area panggung Lagoon Festival terlalu padat saat konser malam.",
    }
    for i in range(10):
        dt_str = f"2026-06-{5 + (i % 10):02d}"
        if i < 3:
            lang = _pop_lang("en")
            txt = safety_texts[i]
            src = "event_postmortem"
            rating = 1
        else:
            lang = _pop_lang()
            txt = crowd_texts[lang]
            src = "survey" if i % 2 == 0 else "crm_complaint"
            rating = 2
        _add(
            source=src,
            dt_str=dt_str,
            pid="P2",
            cid="CAMP-004",
            mkt="CN" if lang == "zh" else "SG",
            lang=lang,
            rating=rating,
            text=txt,
            near_entry=i in (3, 4),
        )

    # 3. Planted: 14 positive CN influencer reviews of P2 (Jun 2026)
    cn_praise = (
        "泻湖音乐灯光节太惊艳了，KOL打卡点出片率超高，体验满分！",
        "和网红朋友一起参加珊瑚岛夏季盛典，舞台灯光和海风氛围绝佳。",
        "Lagoon Creators Summit 的沉浸式互动区非常精彩，强烈推荐给中国游客！",
    )
    for i in range(14):
        lang = _pop_lang("zh")
        _add(
            source="public_review",
            dt_str=f"2026-06-{5 + (i % 10):02d}",
            pid="P2",
            cid="CAMP-004",
            mkt="CN",
            lang=lang,
            rating=5,
            text=cn_praise[i % len(cn_praise)],
            near_entry=i < 3,
        )

    # 4. Remaining 178 rows across precincts/languages/sources (~8% total = 18 GPS mismatches)
    templates = {
        "en": (
            (5, "public_review", "Loved the sunset breeze at {pname}; clean and friendly staff."),
            (4, "survey", "Smooth check-in at {pname} and clear signage from the main walkway."),
            (2, "crm_complaint", "Long shade-pavilion queue and slow drink service at {pname}."),
            (4, "public_review", "Great family day out at {pname}; easy transfer from the pier."),
        ),
        "zh": (
            (5, "public_review", "{pname}风景优美，指示牌清晰，非常适合家庭度假。"),
            (4, "survey", "{pname}活动组织有序，餐饮选择丰富。"),
            (2, "crm_complaint", "{pname}部分区域休息座位偏少，高峰期略显拥挤。"),
        ),
        "ms": (
            (5, "public_review", "Suasana di {pname} sangat nyaman dan bersih untuk keluarga."),
            (4, "survey", "Papan tanda di {pname} mudah difahami dan kakitangan mesra."),
            (2, "crm_complaint", "Masa menunggu di kaunter tiket {pname} agak perlahan."),
        ),
        "id": (
            (5, "public_review", "Pemandangan di {pname} indah dan fasilitas terawat rapi."),
            (4, "survey", "Akses ke {pname} sangat mudah dan ramah anak."),
            (2, "crm_complaint", "Antrean loket di {pname} perlu dipercepat saat akhir pekan."),
        ),
    }

    # Total rows = 18 + 10 + 14 + 178 = 220; 18 mismatches = 8.18% (~8%); >= 15 near_entry (5+2+3+5)
    remaining = len(lang_pool)
    for i in range(remaining):
        lang = _pop_lang()
        camp = completed_meta[i % len(completed_meta)]
        pid = camp["precinct_id"] if i % 3 != 0 else _rand_choice(rng, tuple(precinct_ids))
        pname = precinct_by_id[pid]["precinct_name"]
        opts = templates[lang]
        rating, src, tmpl = opts[i % len(opts)]
        mkt = {"zh": "CN", "ms": "MY", "id": "ID"}.get(lang, _rand_choice(rng, ("SG", "AU")))
        dt_str = (
            camp["start_date"]
            if pid == camp["precinct_id"]
            else _rand_choice(rng, tuple(date_strs))
        )
        _add(
            source=src,
            dt_str=dt_str,
            pid=pid,
            cid=camp["campaign_id"] if pid == camp["precinct_id"] else "",
            mkt=mkt,
            lang=lang,
            rating=rating,
            text=tmpl.format(pname=pname),
            near_entry=i < 6,
            mismatch=i < 18,
        )

    return rows
