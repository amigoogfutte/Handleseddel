"""Handleseddel: fælles handleseddel og fryser for husstanden, med tilbud fra eTilbudsavis."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
from pathlib import Path

from aiohttp import web

from homeassistant.components import frontend
from homeassistant.components.http import HomeAssistantView, StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from .const import (
    APP_URL,
    BUTIKKER,
    DOMAIN,
    MAX_BODY_BYTES,
    MAX_RECORD_BYTES,
    PANEL_URL_PATH,
    STORAGE_DIR,
    TILBUD_MAX_ALDER,
    TJEK_API,
)

_LOGGER = logging.getLogger(__name__)
_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{3,120}$")
WWW = Path(__file__).parent / "www"


class Store:
    """Ét fælles lager for hele husstanden: /config/handleseddel/data.json.

    Indholdet er en samling af poster {id: {...,"updated": ms}}. Ved synkronisering vinder
    den udgave af en post, der senest er ændret. Slettede poster gemmes som {"deleted": true}.
    """

    def __init__(self, root: str, filnavn: str = "data.json") -> None:
        self.root = Path(root)
        self.fil = self.root / filnavn
        self._laas = threading.Lock()

    def ensure(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)

    def _laes(self) -> dict[str, dict]:
        if not self.fil.exists():
            return {}
        try:
            d = json.loads(self.fil.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            _LOGGER.warning("Kunne ikke læse %s", self.fil)
            return {}

    def _skriv(self, data: dict) -> None:
        tmp = self.fil.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.fil)

    def sync(self, indkomne: list, kun_nye: bool = False, admin: bool = True, navn: str = "") -> dict[str, dict]:
        """Flet poster ind og returnér alle poster. kun_nye: tilføj kun poster, der ikke findes.

        admin=False: "Mine tilbud" (kind mittilbud) kan ses af alle, men kun rettes af administratorer.
        """
        with self._laas:
            data = self._laes()
            aendret = False
            for r in indkomne:
                if not isinstance(r, dict):
                    continue
                rid = r.get("id")
                upd = r.get("updated")
                if not isinstance(rid, str) or not _ID_RE.match(rid) or not isinstance(upd, (int, float)):
                    continue
                if len(json.dumps(r, ensure_ascii=False)) > MAX_RECORD_BYTES:
                    continue
                cur = data.get(rid)
                if not admin and (r.get("kind") == "mittilbud" or (cur or {}).get("kind") == "mittilbud"):
                    continue
                if kun_nye and cur is not None:
                    continue
                if cur is None or upd > cur.get("updated", 0):
                    # Hvem skrev varen på? Sættes ud fra den Home Assistant-bruger, der sendte den.
                    if navn and r.get("kind") == "vare" and not r.get("taget") and not r.get("af") and not r.get("deleted"):
                        if cur is None or cur.get("taget") or cur.get("deleted"):
                            r = dict(r, af=navn)
                    data[rid] = r
                    aendret = True
            if aendret:
                self._skriv(data)
            return data

    # --- gemte tilbud, så appen virker hurtigt og ikke spørger eTilbudsavis hele tiden ---
    def laes_tilbud(self) -> dict | None:
        f = self.root / "tilbud.json"
        try:
            return json.loads(f.read_text(encoding="utf-8")) if f.exists() else None
        except (OSError, ValueError):
            return None

    def skriv_tilbud(self, d: dict) -> None:
        f = self.root / "tilbud.json"
        tmp = f.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, f)


STANDARD_HUSSTAND = "hjem"
INGEN = "ingen"  # bruger uden adgang til nogen husstand


class Husstande:
    """Flere husstande på samme Home Assistant. Hver husstand har sit eget lager.

    /config/handleseddel/husstande.json: {"husstande": {id: {"navn": ...}}, "brugere": {user_id: husstand_id}}
    Standard-husstanden ("hjem") bruger data.json, så eksisterende data bliver, hvor de er.
    Brugere, der ikke er knyttet til en husstand, hører til standard-husstanden.
    """

    def __init__(self, root: str, standard: Store) -> None:
        self.root = Path(root)
        self.fil = self.root / "husstande.json"
        self._laas = threading.Lock()
        self._stores: dict[str, Store] = {STANDARD_HUSSTAND: standard}

    def laes(self) -> dict:
        try:
            d = json.loads(self.fil.read_text(encoding="utf-8")) if self.fil.exists() else {}
        except (OSError, ValueError):
            d = {}
        if not isinstance(d, dict):
            d = {}
        d.setdefault("husstande", {})
        d.setdefault("brugere", {})
        d["husstande"].setdefault(STANDARD_HUSSTAND, {"navn": "Rønningevej 12"})
        return d

    def _skriv(self, d: dict) -> None:
        tmp = self.fil.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.fil)

    def for_bruger(self, user_id: str | None) -> tuple[str, str]:
        d = self.laes()
        hid = d["brugere"].get(user_id or "", d.get("ny", STANDARD_HUSSTAND))
        if hid == INGEN or hid not in d["husstande"]:
            return INGEN, "Ingen"
        return hid, d["husstande"][hid].get("navn", hid)

    def migrer(self, bruger_ids: list[str]) -> None:
        """Første gang: alle nuværende brugere beholder adgang til standard-husstanden,
        og nye brugere starter uden adgang ("ingen"), indtil en administrator vælger for dem."""
        with self._laas:
            d = self.laes()
            if "ny" in d:
                return
            for uid in bruger_ids:
                d["brugere"].setdefault(uid, STANDARD_HUSSTAND)
            d["ny"] = INGEN
            self._skriv(d)

    def store(self, hid: str) -> Store:
        if hid not in self._stores:
            self._stores[hid] = Store(str(self.root), f"data-{hid}.json")
        return self._stores[hid]

    def store_for(self, user) -> tuple[str, Store | None]:
        hid, _ = self.for_bruger(getattr(user, "id", None))
        return hid, (None if hid == INGEN else self.store(hid))

    def aendr(self, handling: str, obj: dict) -> dict:
        with self._laas:
            d = self.laes()
            if handling == "opret":
                navn = str(obj.get("navn") or "").strip()[:60]
                if not navn:
                    raise ValueError("Skriv et navn")
                base = re.sub(r"[^a-z0-9]+", "-", navn.lower().replace("æ", "ae").replace("ø", "oe").replace("å", "aa")).strip("-")[:30] or "husstand"
                hid, n = base, 2
                while hid in d["husstande"]:
                    hid, n = f"{base}-{n}", n + 1
                d["husstande"][hid] = {"navn": navn}
            elif handling == "omdoeb":
                hid = obj.get("id")
                navn = str(obj.get("navn") or "").strip()[:60]
                if hid not in d["husstande"] or not navn:
                    raise ValueError("Ukendt husstand")
                d["husstande"][hid]["navn"] = navn
            elif handling == "tildel":
                uid, hid = obj.get("bruger"), obj.get("husstand")
                if not isinstance(uid, str) or (hid != INGEN and hid not in d["husstande"]):
                    raise ValueError("Ukendt bruger eller husstand")
                d["brugere"][uid] = hid
            elif handling == "slet":
                hid = obj.get("id")
                if hid == STANDARD_HUSSTAND or hid not in d["husstande"]:
                    raise ValueError("Kan ikke slettes")
                if hid in d["brugere"].values():
                    raise ValueError("Flyt først brugerne til en anden husstand")
                del d["husstande"][hid]  # data-<id>.json bliver liggende som sikkerhedskopi
            else:
                raise ValueError("Ukendt handling")
            self._skriv(d)
            return d


class HusstandView(HomeAssistantView):
    """Kun administrator. GET: husstande og brugere. POST {"handling": ..., ...}: ret."""

    url = "/api/handleseddel/husstande"
    name = "api:handleseddel:husstande"
    requires_auth = True

    def __init__(self, hass: HomeAssistant, hus: Husstande) -> None:
        self.hass = hass
        self.hus = hus

    async def _svar(self, d: dict) -> web.Response:
        users = await self.hass.auth.async_get_users()
        ny = d.get("ny", STANDARD_HUSSTAND)

        def hus(uid: str) -> str:
            h = d["brugere"].get(uid, ny)
            return h if h in d["husstande"] else INGEN

        brugere = [{"id": u.id, "navn": u.name or "", "husstand": hus(u.id)} for u in users if not u.system_generated and u.is_active]
        husstande = [{"id": k, "navn": v.get("navn", k), "standard": k == STANDARD_HUSSTAND} for k, v in d["husstande"].items()]
        return self.json({"husstande": husstande, "brugere": sorted(brugere, key=lambda b: b["navn"].lower())})

    async def get(self, request: web.Request) -> web.Response:
        user = request.get("hass_user")
        if not (user and user.is_admin):
            return self.json_message("Kun administrator", 403)
        d = await self.hass.async_add_executor_job(self.hus.laes)
        return await self._svar(d)

    async def post(self, request: web.Request) -> web.Response:
        user = request.get("hass_user")
        if not (user and user.is_admin):
            return self.json_message("Kun administrator", 403)
        try:
            obj = await request.json()
        except ValueError:
            return self.json_message("Ugyldig JSON", 400)
        if not isinstance(obj, dict):
            return self.json_message("Forkert indhold", 400)
        try:
            d = await self.hass.async_add_executor_job(self.hus.aendr, str(obj.get("handling") or ""), obj)
        except ValueError as err:
            return self.json_message(str(err), 400)
        return await self._svar(d)


SENSOR_ID = "sensor.handleseddel"


def opdater_sensor(hass: HomeAssistant, data: dict) -> None:
    """Vis sedlen i Home Assistant: antal varer + hvem der skrev hvad og hvornår."""
    varer = [r for r in data.values() if isinstance(r, dict) and r.get("kind") == "vare"
             and not r.get("deleted") and not r.get("taget")]
    varer.sort(key=lambda r: r.get("oprettet") or 0)
    # Flere sedler: varer uden "seddel" står på standard-sedlen
    sedler = {k: v.get("navn") for k, v in data.items() if isinstance(v, dict) and v.get("kind") == "seddel" and not v.get("deleted")}
    std = sedler.get("sd-standard") or "Handleseddel"

    def seddel(r):
        return sedler.get(r.get("seddel")) or std

    def tid(ms):
        try:
            return dt_util.as_local(dt_util.utc_from_timestamp(ms / 1000)).isoformat(timespec="minutes")
        except (TypeError, ValueError, OverflowError):
            return None

    hass.states.async_set(SENSOR_ID, len(varer), {
        "friendly_name": "Handleseddel",
        "icon": "mdi:cart-outline",
        "unit_of_measurement": "varer",
        "varer": [{"navn": r.get("navn", ""), "antal": r.get("antal", 1), "af": r.get("af", ""),
                   "tilfoejet": tid(r.get("oprettet")), "seddel": seddel(r)} for r in varer],
    })


class SyncView(HomeAssistantView):
    """GET: alle poster. POST {"poster":[...]}: flet ind og få alle poster tilbage."""

    url = "/api/handleseddel/sync"
    name = "api:handleseddel:sync"
    requires_auth = True

    def __init__(self, hass: HomeAssistant, hus: Husstande) -> None:
        self.hass = hass
        self.hus = hus

    async def get(self, request: web.Request) -> web.Response:
        hid, store = await self.hass.async_add_executor_job(self.hus.store_for, request.get("hass_user"))
        if store is None:
            return self.json({"message": "Ingen adgang", "husstand": INGEN}, 403)
        data = await self.hass.async_add_executor_job(store.sync, [])
        if hid == STANDARD_HUSSTAND:
            opdater_sensor(self.hass, data)
        return self.json({"poster": list(data.values()), "husstand": hid})

    async def post(self, request: web.Request) -> web.Response:
        body = await request.read()
        if len(body) > MAX_BODY_BYTES:
            return self.json_message("For stor", 413)
        try:
            obj = json.loads(body)
        except ValueError:
            return self.json_message("Ugyldig JSON", 400)
        poster = obj.get("poster") if isinstance(obj, dict) else None
        if not isinstance(poster, list):
            return self.json_message("Forkert indhold", 400)
        user = request.get("hass_user")
        admin = bool(user and user.is_admin)
        hid, store = await self.hass.async_add_executor_job(self.hus.store_for, user)
        if store is None:
            return self.json({"message": "Ingen adgang", "husstand": INGEN}, 403)
        # Har enheden data fra en anden husstand (fx efter skift af bruger), må de ikke blandes ind.
        if isinstance(obj.get("husstand"), str) and obj["husstand"] and obj["husstand"] != hid:
            return self.json({"husstand": hid, "skift": True}, 409)
        navn = getattr(user, "name", "") or ""
        data = await self.hass.async_add_executor_job(lambda: store.sync(poster, admin=admin, navn=navn))
        if hid == STANDARD_HUSSTAND:
            opdater_sensor(self.hass, data)
        return self.json({"poster": list(data.values()), "husstand": hid})


# --- import fra Home Assistants egne lister (todo) ---

_TAELLE_ENHEDER = {
    "stk": "stk", "stk.": "stk", "pose": "pose", "poser": "pose", "pakke": "pakke", "pakker": "pakke",
    "bakke": "bakke", "bakker": "bakke", "æske": "æske", "æsker": "æske", "rulle": "rulle", "ruller": "rulle",
}


def _fortolk(tekst: str) -> tuple[str, float, str]:
    """"Rundstykker 4 poser" -> ("Rundstykker", 4, "pose"); "2 fiskefileter" -> ("Fiskefileter", 2, "").

    Vægt (kg, g) bliver stående i navnet, fordi det beskriver varen og ikke antallet.
    """
    s = " ".join((tekst or "").split())
    m = re.match(r"^(.*?)\s+(?:ca\.?\s+)?(\d+(?:[.,]\d+)?)\s*([A-Za-zæøåÆØÅ.]+)?$", s)
    if m and m.group(1):
        enhed = (m.group(3) or "").lower()
        if enhed in _TAELLE_ENHEDER:
            return m.group(1).strip(), float(m.group(2).replace(",", ".")), _TAELLE_ENHEDER[enhed]
    m = re.match(r"^(\d+)\s+([^\d/].*)$", s)
    if m:
        navn = m.group(2).strip()
        return navn[:1].upper() + navn[1:], float(m.group(1)), ""
    return s, 1.0, ""


def _rent_id(prefix: str, raw: str) -> str:
    return (prefix + re.sub(r"[^A-Za-z0-9_.:-]", "", raw or ""))[:120]


class ImportView(HomeAssistantView):
    """POST: hent varer fra Home Assistants lister (Fryser-… og Indkøbsliste) én gang.

    Lister hvis navn indeholder "fryser" bliver til skuffer i fryseren, "Indkøbsliste" bliver til sedlen.
    Varer, der allerede er hentet, hentes ikke igen.
    """

    url = "/api/handleseddel/importer"
    name = "api:handleseddel:importer"
    requires_auth = True

    def __init__(self, hass: HomeAssistant, hus: Husstande) -> None:
        self.hass = hass
        self.hus = hus

    async def post(self, request: web.Request) -> web.Response:
        hid, store = await self.hass.async_add_executor_job(self.hus.store_for, request.get("hass_user"))
        if store is None:
            return self.json({"message": "Ingen adgang", "husstand": INGEN}, 403)
        if hid != STANDARD_HUSSTAND:
            # Home Assistants egne lister hører til standard-husstanden – andre husstande starter tomme.
            data = await self.hass.async_add_executor_job(store.sync, [])
            return self.json({"skuffer": 0, "fryser": 0, "seddel": 0, "poster": list(data.values())})
        nu = int(time.time() * 1000)
        poster: list[dict] = []
        skuffer = fryser = seddel = 0
        stater = sorted(self.hass.states.async_all("todo"), key=lambda s: s.entity_id)
        for st in stater:
            navn = str(st.attributes.get("friendly_name") or st.entity_id)
            lav = navn.lower()
            er_fryser = "fryser" in lav
            er_seddel = (not er_fryser) and ("indkøb" in lav or "shopping" in lav or "handle" in lav)
            if not er_fryser and not er_seddel:
                continue
            try:
                svar = await self.hass.services.async_call(
                    "todo", "get_items", {"entity_id": st.entity_id, "status": ["needs_action"]},
                    blocking=True, return_response=True,
                )
            except Exception:  # noqa: BLE001
                _LOGGER.warning("Kunne ikke hente %s", st.entity_id)
                continue
            items = ((svar or {}).get(st.entity_id) or {}).get("items") or []
            if er_fryser:
                sk_navn = re.sub(r"^\s*fryser\s*[-–:]?\s*", "", navn, flags=re.I).strip() or navn
                sk_navn = sk_navn[:1].upper() + sk_navn[1:]
                sk_id = _rent_id("sk-", st.entity_id.split(".", 1)[1])
                poster.append({"id": sk_id, "kind": "skuffe", "navn": sk_navn, "orden": skuffer, "updated": nu})
                skuffer += 1
                for it in items:
                    n, antal, enhed = _fortolk(str(it.get("summary") or ""))
                    if not n:
                        continue
                    poster.append({"id": _rent_id("f-", it.get("uid") or n), "kind": "frys", "navn": n,
                                   "antal": antal, "enhed": enhed, "skuffe": sk_id, "lagtInd": nu, "updated": nu})
                    fryser += 1
            else:
                for it in items:
                    n = " ".join(str(it.get("summary") or "").split())
                    if not n:
                        continue
                    poster.append({"id": _rent_id("v-", it.get("uid") or n), "kind": "vare", "navn": n,
                                   "taget": False, "oprettet": nu, "updated": nu})
                    seddel += 1
        data = await self.hass.async_add_executor_job(lambda: store.sync(poster, kun_nye=True))
        return self.json({"skuffer": skuffer, "fryser": fryser, "seddel": seddel, "poster": list(data.values())})


# --- tilbud fra eTilbudsavis ---

def _slank(o: dict, butik: str) -> dict | None:
    """Behold kun det, appen bruger."""
    try:
        pris = (o.get("pricing") or {}).get("price")
        q = o.get("quantity") or {}
        size = q.get("size") or {}
        unit = ((q.get("unit") or {}).get("symbol")) or ""
        return {
            "id": o.get("id"),
            "butik": butik,
            "titel": (o.get("heading") or "").strip(),
            "tekst": (o.get("description") or "").strip()[:400],
            "pris": pris,
            "foer": (o.get("pricing") or {}).get("pre_price"),
            "fra": o.get("run_from"),
            "til": o.get("run_till"),
            "billede": ((o.get("images") or {}).get("thumb")) or "",
            "maengde": {"fra": size.get("from"), "til": size.get("to"), "enhed": unit},
        }
    except (AttributeError, TypeError):
        return None


class Tilbud:
    """Henter og gemmer aktuelle tilbud for de valgte butikker."""

    def __init__(self, hass: HomeAssistant, store: Store) -> None:
        self.hass = hass
        self.store = store
        self._laas = asyncio.Lock()
        self._cache: dict | None = None

    async def _hent_butik(self, butik: str, dealer_id: str) -> list[dict]:
        session = async_get_clientsession(self.hass)
        lat = self.hass.config.latitude or 55.68
        lng = self.hass.config.longitude or 12.57
        ud: list[dict] = []
        for offset in range(0, 3000, 100):
            params = {"dealer_ids": dealer_id, "r_lat": str(lat), "r_lng": str(lng), "r_radius": "30000",
                      "limit": "100", "offset": str(offset)}
            async with session.get(TJEK_API, params=params, timeout=30,
                                   headers={"Accept": "application/json"}) as r:
                if r.status != 200:
                    raise RuntimeError(f"eTilbudsavis svarede {r.status}")
                side = await r.json(content_type=None)
            if not isinstance(side, list) or not side:
                break
            ud += [x for x in (_slank(o, butik) for o in side if isinstance(o, dict)) if x and x.get("id")]
            if len(side) < 100:
                break
        return ud

    async def hent(self, frisk: bool = False) -> dict:
        async with self._laas:
            if self._cache is None:
                self._cache = await self.hass.async_add_executor_job(self.store.laes_tilbud)
            c = self._cache
            if c and not frisk and time.time() - c.get("hentet", 0) < TILBUD_MAX_ALDER:
                return c
            alle: list[dict] = []
            fejl: list[str] = []
            for butik, (dealer_id, navn) in BUTIKKER.items():
                try:
                    alle += await self._hent_butik(butik, dealer_id)
                except Exception as e:  # noqa: BLE001
                    _LOGGER.warning("Kunne ikke hente tilbud fra %s: %s", navn, e)
                    fejl.append(navn)
                    # behold de gamle tilbud for butikken, hvis vi har dem
                    if c:
                        alle += [t for t in c.get("tilbud", []) if t.get("butik") == butik]
            if not alle and c:
                return dict(c, fejl=fejl)
            ny = {"hentet": time.time(), "tilbud": alle, "fejl": fejl,
                  "butikker": {k: v[1] for k, v in BUTIKKER.items()}}
            self._cache = ny
            await self.hass.async_add_executor_job(self.store.skriv_tilbud, ny)
            return ny


class TilbudView(HomeAssistantView):
    """GET: aktuelle tilbud fra Rema 1000, Netto og Brugsen. ?frisk=1 henter forfra."""

    url = "/api/handleseddel/tilbud"
    name = "api:handleseddel:tilbud"
    requires_auth = True

    def __init__(self, tilbud: Tilbud) -> None:
        self.tilbud = tilbud

    async def get(self, request: web.Request) -> web.Response:
        d = await self.tilbud.hent(frisk=request.query.get("frisk") == "1")
        return self.json(d)


# --- læs et tilbud fra et billede med Home Assistants AI-opgave (fx Google Gemini) ---

STRUKTUR = {
    "navn": {"description": "Varens navn kort og som man ville skrive det på en indkøbsliste, fx 'Kaffe' eller 'Hakket oksekød'. Uden mærke, medmindre mærket er det vigtige.", "required": True, "selector": {"text": {}}},
    "fulde_navn": {"description": "Varens fulde navn som det står på tilbuddet, med mærke og størrelse.", "required": False, "selector": {"text": {}}},
    "pris": {"description": "Tilbudsprisen i kroner som tal, fx 35 eller 9.95. Tom hvis den ikke kan ses.", "required": False, "selector": {"number": {"mode": "box", "step": 0.01}}},
    "foer_pris": {"description": "Normalprisen/førprisen i kroner, hvis den står der.", "required": False, "selector": {"number": {"mode": "box", "step": 0.01}}},
    "butik": {"description": "Butikken: 'netto', 'rema', 'brugsen' eller 'anden'. Netto+ og personlige tilbud i Netto-appen er 'netto'.", "required": False, "selector": {"select": {"options": ["netto", "rema", "brugsen", "anden"]}}},
    "butik_navn": {"description": "Butikkens navn hvis butik er 'anden'.", "required": False, "selector": {"text": {}}},
    "slutdato": {"description": "Sidste dag tilbuddet gælder, som ÅÅÅÅ-MM-DD. Regn den ud fra dagens dato, hvis der står fx 'slutter om 3 dage' eller 'gælder til søndag'. Tom hvis det ikke står.", "required": False, "selector": {"text": {}}},
    "note": {"description": "Kort vigtig betingelse, fx 'max 2 stk.', 'ved køb af 3', 'kræver Netto+'. Tom hvis ingen.", "required": False, "selector": {"text": {}}},
    "box_2d": {"description": "Produktbilledets placering som [ymin, xmin, ymax, xmax] normaliseret til 0-1000. Boksen skal stramt omslutte selve varen/pakken på billedet for netop dette tilbud – ikke tekst, pris eller hele kortet.", "required": False, "selector": {"text": {}}},
}


class LaesView(HomeAssistantView):
    """POST {"billede": "<base64 jpeg>"}: læs vare, pris, slutdato og produktbilledets placering."""

    url = "/api/handleseddel/laes"
    name = "api:handleseddel:laes"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def post(self, request: web.Request) -> web.Response:
        import base64
        import datetime as dt
        import uuid

        user = request.get("hass_user")
        if not (user and user.is_admin):
            return self.json_message("Kun administratorer kan oprette tilbud", 403)
        entiteter = self.hass.states.async_entity_ids("ai_task")
        if not entiteter:
            return self.json_message("Ingen AI sat op i Home Assistant (fx Google Gemini).", 409)
        body = await request.read()
        if len(body) > 8 * 1024 * 1024:
            return self.json_message("Billedet er for stort", 413)
        try:
            raw = base64.b64decode(json.loads(body)["billede"].split(",")[-1])
        except (ValueError, KeyError, TypeError):
            return self.json_message("Ugyldigt billede", 400)
        media_root = Path(self.hass.config.media_dirs.get("local") or self.hass.config.path("media"))
        mappe = media_root / "handleseddel"
        navn = f"{uuid.uuid4().hex}.jpg"

        def gem() -> None:
            mappe.mkdir(parents=True, exist_ok=True)
            (mappe / navn).write_bytes(raw)

        await self.hass.async_add_executor_job(gem)
        idag = dt.date.today()
        ugedag = ["mandag", "tirsdag", "onsdag", "torsdag", "fredag", "lørdag", "søndag"][idag.weekday()]
        vedhaeft = [{"media_content_id": f"media-source://media_source/local/handleseddel/{navn}",
                     "media_content_type": "image/jpeg"}]

        async def kald(instruktion: str) -> dict:
            async def en_gang() -> dict:
                return await self.hass.services.async_call(
                    "ai_task", "generate_data",
                    {"task_name": "Handleseddel: læs tilbud", "entity_id": entiteter[0],
                     "instructions": instruktion, "attachments": vedhaeft},
                    blocking=True, return_response=True,
                )
            try:
                return await en_gang()
            except Exception:  # noqa: BLE001
                # Google svarer af og til "travlt" (503) – prøv én gang til
                await asyncio.sleep(3)
                return await en_gang()

        async def spoerg() -> dict:
            return await kald((
                        f"I dag er {ugedag} {idag.isoformat()}. Billedet er et tilbud fra en dansk dagligvarebutik, "
                        "ofte et skærmbillede af et personligt tilbud i Netto-appen (Netto+), eller et foto af et skilt/en avis. "
                        "Find ALLE tilbud på billedet (det kan være ét eller mange). "
                        "Svar KUN med en JSON-liste uden anden tekst, ét objekt pr. tilbud med disse felter:\n"
                        + "\n".join(f'- "{k}": {v["description"]}' for k, v in STRUKTUR.items())
                        + "\nUdelad felter, du ikke kan se. Svar på dansk. "
                        "Giv ALTID box_2d for hvert tilbud, hvor varen kan ses på billedet. Tal skal være tal, ikke tekst."
                    ))

        try:
            try:
                svar = await spoerg()
            except Exception as e:  # noqa: BLE001
                _LOGGER.warning("AI kunne ikke læse billedet: %s", e)
                return self.json_message(f"AI kunne ikke læse billedet: {e}", 502)
            liste = _laes_json_liste((svar or {}).get("data"))
            if not liste:
                return self.json_message("Fandt ingen tilbud på billedet", 422)
            # Anden runde: find produktbilledet for de tilbud, der mangler en boks
            mangler = [t for t in liste if "boks_x1" not in t]
            if mangler:
                navne = "\n".join(f"- {t.get('fulde_navn') or t.get('navn')}" for t in mangler)
                try:
                    svar2 = await kald(
                        "Find produktbilledet (selve varen/pakken) for hver af disse varer på billedet:\n" + navne +
                        "\nSvar KUN med en JSON-liste: [{\"navn\": \"<navnet præcis som ovenfor>\", \"box_2d\": [ymin, xmin, ymax, xmax]}] "
                        "med koordinater normaliseret til 0-1000. Boksen skal stramt omslutte varen, ikke tekst og pris."
                    )
                    for b in _laes_json_liste((svar2 or {}).get("data")):
                        if "boks_x1" not in b:
                            continue
                        n = str(b.get("navn") or "").strip().lower()
                        for t in mangler:
                            if "boks_x1" not in t and n in (str(t.get("fulde_navn") or "").strip().lower(), str(t.get("navn") or "").strip().lower()):
                                for k in ("boks_x1", "boks_y1", "boks_x2", "boks_y2"):
                                    t[k] = b[k]
                                break
                except Exception as e:  # noqa: BLE001
                    _LOGGER.info("Kunne ikke finde varebilleder i anden runde: %s", e)
        finally:
            await self.hass.async_add_executor_job(lambda: (mappe / navn).unlink(missing_ok=True))
        return self.json({"tilbud": liste})


def _laes_json_liste(data) -> list[dict]:
    """AI-svaret er en JSON-liste som tekst (evt. i ```json ... ```). Gør den til en liste af tilbud."""
    if isinstance(data, list):
        raw = data
    elif isinstance(data, dict):
        raw = [data]
    else:
        tekst = str(data or "").strip()
        m = re.search(r"```(?:json)?\s*(.*?)```", tekst, re.S)
        if m:
            tekst = m.group(1).strip()
        start = min([i for i in (tekst.find("["), tekst.find("{")) if i >= 0], default=-1)
        if start < 0:
            return []
        try:
            raw = json.loads(tekst[start:])
        except ValueError:
            slut = max(tekst.rfind("]"), tekst.rfind("}"))
            try:
                raw = json.loads(tekst[start:slut + 1])
            except ValueError:
                return []
        if isinstance(raw, dict):
            raw = raw.get("tilbud") if isinstance(raw.get("tilbud"), list) else [raw]
    ud = []
    for t in raw if isinstance(raw, list) else []:
        if not isinstance(t, dict) or not str(t.get("navn") or "").strip():
            continue
        bx = t.pop("box_2d", None)
        if isinstance(bx, str):
            try:
                bx = json.loads(bx)
            except ValueError:
                bx = [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", bx)]
        if isinstance(bx, (list, tuple)) and len(bx) == 4:
            try:
                ymin, xmin, ymax, xmax = (float(x) for x in bx)
                sk = 1000.0 if max(ymin, xmin, ymax, xmax) > 1.001 else 1.0
                t["boks_x1"], t["boks_y1"], t["boks_x2"], t["boks_y2"] = xmin / sk, ymin / sk, xmax / sk, ymax / sk
            except (TypeError, ValueError):
                pass
        for k in ("pris", "foer_pris", "boks_x1", "boks_y1", "boks_x2", "boks_y2"):
            v = t.get(k)
            if isinstance(v, str):
                try:
                    t[k] = float(v.replace(",", ".").replace("kr", "").strip())
                except ValueError:
                    t[k] = None
        ud.append(t)
    return ud[:20]



class MigView(HomeAssistantView):
    """GET: hvem er logget ind, og er det en administrator?"""

    url = "/api/handleseddel/mig"
    name = "api:handleseddel:mig"
    requires_auth = True

    def __init__(self, hass: HomeAssistant, hus: Husstande) -> None:
        self.hass = hass
        self.hus = hus

    async def get(self, request: web.Request) -> web.Response:
        user = request.get("hass_user")
        hid, navn = await self.hass.async_add_executor_job(self.hus.for_bruger, getattr(user, "id", None))
        return self.json({"navn": getattr(user, "name", "") or "", "admin": bool(user and user.is_admin),
                          "husstand": hid, "husstandNavn": navn})

class AppRedirectView(HomeAssistantView):
    """Kort adresse: /handleseddel-start → appen."""

    url = "/handleseddel-start"
    name = "handleseddel:start"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        raise web.HTTPFound(f"{APP_URL}/index.html")


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Sæt integrationen op."""
    store = Store(hass.config.path(STORAGE_DIR))
    await hass.async_add_executor_job(store.ensure)

    data = hass.data.setdefault(DOMAIN, {})
    if not data.get("http_registered"):
        # HTTP-ruter kan ikke fjernes igen, så de registreres kun én gang pr. opstart.
        await hass.http.async_register_static_paths([StaticPathConfig(APP_URL, str(WWW), False)])
        tilbud = Tilbud(hass, store)
        hus = Husstande(hass.config.path(STORAGE_DIR), store)
        users = await hass.auth.async_get_users()
        await hass.async_add_executor_job(hus.migrer, [u.id for u in users if not u.system_generated])
        for view in (SyncView(hass, hus), ImportView(hass, hus), TilbudView(tilbud), LaesView(hass), MigView(hass, hus),
                     HusstandView(hass, hus), AppRedirectView()):
            hass.http.register_view(view)
        data["http_registered"] = True

    opdater_sensor(hass, await hass.async_add_executor_job(store.sync, []))

    frontend.async_register_built_in_panel(
        hass,
        component_name="iframe",
        sidebar_title="Handleseddel",
        sidebar_icon="mdi:cart-outline",
        frontend_url_path=PANEL_URL_PATH,
        config={"url": f"{APP_URL}/index.html"},
        require_admin=False,
        update=True,
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Fjern sidepanelet."""
    frontend.async_remove_panel(hass, PANEL_URL_PATH)
    return True
