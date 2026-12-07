import asyncio
import os
from typing import Dict, List
from urllib.parse import quote

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

app = FastAPI(title="RGAPI-061e57ce-8c85-4780-9559-eb04addea12a")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

RIOT_API_KEY = os.getenv("RIOT_API_KEY", "").strip()

TIER_BASE_SCORES: Dict[str, float] = {
    "CHALLENGER": 100.0,
    "GRANDMASTER": 96.0,
    "MASTER": 91.0,
    "DIAMOND": 82.0,
    "EMERALD": 65.0,
    "PLATINUM": 52.0,
    "GOLD": 42.0,
    "SILVER": 32.0,
    "BRONZE": 22.0,
    "IRON": 14.0,
}

DIVISION_BONUS: Dict[str, float] = {
    "I": 3.0,
    "II": 1.5,
    "III": 0.0,
    "IV": -1.5,
}

LANES = ["TOP", "JUG", "MID", "ADC", "SUP"]
ROLE_MAP = {
    "TOP": "TOP",
    "JUNGLE": "JUG",
    "MIDDLE": "MID",
    "BOTTOM": "ADC",
    "UTILITY": "SUP",
}


class ScoreResponse(BaseModel):
    game_name: str
    tag_line: str
    tier: str
    rank: str
    lp: int
    tier_score: float
    recent_performance_bonus: float
    final_score: float
    recent_matches: int
    recent_win_rate: float
    recent_kda: float
    lane_scores: Dict[str, float]
    lane_play_counts: Dict[str, int]
    most_lane: str


def calc_tier_base(tier: str, rank: str, lp: int) -> float:
    t_upper = (tier or "UNRANKED").upper()
    if t_upper == "UNRANKED":
        return 10.0
    base = TIER_BASE_SCORES.get(t_upper, 20.0)
    if t_upper in ("CHALLENGER", "GRANDMASTER", "MASTER"):
        lp_bonus = min(6.0, max(0.0, (lp or 0) / 200.0))
        return round(min(100.0, base + lp_bonus), 1)
    div_bonus = DIVISION_BONUS.get((rank or "IV").upper(), 0.0)
    return round(min(100.0, max(0.0, base + div_bonus)), 1)


async def fetch_match_detail(
    client: httpx.AsyncClient,
    match_id: str,
    headers: Dict[str, str],
):
    try:
        res = await client.get(
            f"https://asia.api.riotgames.com/lol/match/v5/matches/{quote(match_id, safe='')}",
            headers=headers,
        )
        if res.status_code == 200:
            return res.json()
    except httpx.HTTPError:
        return None
    return None


async def build_score_response(
    game_name: str,
    tag_line: str,
    main_lane: str = "MID",
    sub_lane: str = "TOP",
    match_count: int = 10,
) -> ScoreResponse:
    if not RIOT_API_KEY:
        raise HTTPException(
            status_code=500,
            detail="RIOT_API_KEY 환경변수가 설정되지 않았습니다.",
        )

    clean_name = game_name.strip()
    clean_tag = tag_line.strip()
    if not clean_name or not clean_tag:
        raise HTTPException(status_code=400, detail="닉네임과 태그를 모두 입력해 주세요.")

    headers = {"X-Riot-Token": RIOT_API_KEY}
    safe_count = max(1, min(15, match_count))
    enc_name = quote(clean_name, safe="")
    enc_tag = quote(clean_tag, safe="")

    async with httpx.AsyncClient(timeout=12.0) as client:
        acc_res = await client.get(
            f"https://asia.api.riotgames.com/riot/account/v1/accounts/by-riot-id/{enc_name}/{enc_tag}",
            headers=headers,
        )
        if acc_res.status_code == 404:
            raise HTTPException(status_code=404, detail="Riot 계정을 찾을 수 없습니다.")
        if acc_res.status_code != 200:
            raise HTTPException(
                status_code=acc_res.status_code,
                detail=f"Riot 계정 조회 오류 ({acc_res.status_code})",
            )

        puuid = acc_res.json().get("puuid")
        if not puuid:
            raise HTTPException(status_code=502, detail="PUUID 정보를 받지 못했습니다.")

        league_task = client.get(
            f"https://kr.api.riotgames.com/lol/league/v4/entries/by-puuid/{quote(puuid, safe='')}",
            headers=headers,
        )
        ids_task = client.get(
            f"https://asia.api.riotgames.com/lol/match/v5/matches/by-puuid/{quote(puuid, safe='')}/ids",
            params={"count": safe_count},
            headers=headers,
        )
        league_res, ids_res = await asyncio.gather(league_task, ids_task)

        tier, rank, lp = "UNRANKED", "", 0
        if league_res.status_code == 200:
            entries = league_res.json()
            solo = next((e for e in entries if e.get("queueType") == "RANKED_SOLO_5x5"), None)
            flex = next((e for e in entries if e.get("queueType") == "RANKED_FLEX_SR"), None)
            chosen = solo or flex
            if chosen:
                tier = chosen.get("tier", "UNRANKED")
                rank = chosen.get("rank", "")
                lp = int(chosen.get("lp", 0) or 0)

        tier_score = calc_tier_base(tier, rank, lp)

        match_ids: List[str] = ids_res.json() if ids_res.status_code == 200 else []
        match_details = await asyncio.gather(
            *(fetch_match_detail(client, mid, headers) for mid in match_ids)
        )

    wins = 0
    total_games = 0
    kills = 0
    deaths = 0
    assists = 0
    lane_counts = {lane: 0 for lane in LANES}
    lane_wins = {lane: 0 for lane in LANES}

    for detail in match_details:
        if not detail:
            continue
        info = detail.get("info", {})
        participants = info.get("participants", [])
        me = next((p for p in participants if p.get("puuid") == puuid), None)
        if not me:
            continue

        total_games += 1
        won = bool(me.get("win"))
        if won:
            wins += 1
        kills += int(me.get("kills", 0) or 0)
        deaths += int(me.get("deaths", 0) or 0)
        assists += int(me.get("assists", 0) or 0)

        mapped_lane = ROLE_MAP.get(str(me.get("teamPosition", "")).upper())
        if mapped_lane in lane_counts:
            lane_counts[mapped_lane] += 1
            if won:
                lane_wins[mapped_lane] += 1

    win_rate = round((wins / total_games) * 100, 1) if total_games > 0 else 50.0
    kda = round((kills + assists) / max(1, deaths), 2) if total_games > 0 else 2.0

    wr_delta = (win_rate - 50.0) * 0.12
    kda_delta = max(-2.0, min(3.0, (kda - 2.5) * 0.8))
    recent_bonus = round(max(-5.0, min(6.0, wr_delta + kda_delta)), 1)

    final_score = round(min(100.0, max(0.0, tier_score + recent_bonus)), 1)

    most_lane = max(LANES, key=lambda l: lane_counts[l]) if any(lane_counts.values()) else "MID"
    main_u = main_lane.upper() if main_lane.upper() in LANES else most_lane
    sub_u = sub_lane.upper() if sub_lane.upper() in LANES else "TOP"

    lane_scores: Dict[str, float] = {}
    for lane in LANES:
        mult = 0.88
        if lane == main_u:
            mult = 1.0
        elif lane == sub_u:
            mult = 0.95

        plays = lane_counts[lane]
        play_bonus = min(2.0, plays * 0.35) if total_games > 0 else 0.0
        l_wr = (lane_wins[lane] / plays) if plays > 0 else 0.5
        wr_adj = (l_wr - 0.5) * 3.0 if plays >= 2 else 0.0

        val = min(100.0, max(0.0, final_score * mult + play_bonus + wr_adj))
        lane_scores[lane] = round(val, 1)

    return ScoreResponse(
        game_name=clean_name,
        tag_line=clean_tag,
        tier=tier,
        rank=rank,
        lp=lp,
        tier_score=tier_score,
        recent_performance_bonus=recent_bonus,
        final_score=final_score,
        recent_matches=total_games,
        recent_win_rate=win_rate,
        recent_kda=kda,
        lane_scores=lane_scores,
        lane_play_counts=lane_counts,
        most_lane=most_lane,
    )


@app.get("/api/analyze", response_model=ScoreResponse)
async def analyze_summoner(
    game_name: str,
    tag_line: str,
    main_lane: str = "MID",
    sub_lane: str = "TOP",
    match_count: int = 10,
):
    return await build_score_response(
        game_name=game_name,
        tag_line=tag_line,
        main_lane=main_lane,
        sub_lane=sub_lane,
        match_count=match_count,
    )


@app.get("/api/summoner", response_model=ScoreResponse)
async def get_summoner_compat(
    gameName: str,
    tagLine: str,
    mainLane: str = "MID",
    subLane: str = "TOP",
    matchCount: int = 10,
):
    return await build_score_response(
        game_name=gameName,
        tag_line=tagLine,
        main_lane=mainLane,
        sub_lane=subLane,
        match_count=matchCount,
    )
