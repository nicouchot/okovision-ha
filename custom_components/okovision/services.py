"""Services OkoVision : import_history et reset_history.

Deux types de statistiques sont gérées :

A) STATISTIQUES EXTERNES (source=DOMAIN, id="okovision:xxx")
   → cumul_kwh et cumul_cout_eur (tableau Énergie HA), cumul_kg (pellets)
   → Datées du jour de consommation (minuit de J), et non du jour de publication
   → Mises à jour automatiquement après chaque fetch du DailyCoordinator

B) STATISTIQUES RECORDER (source="recorder", id=entity_id)
   → Sensors journaliers (conso_*,  nb_cycle, dju)   : crénelage quotidien
   → Sensors cumulatifs (cumul_*)                     : courbe progressive
   → Températures (tc_ext_*)                          : interpolation douce
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta
from typing import Any

from homeassistant.const import UnitOfEnergy, UnitOfMass, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .api import OkovisionApiClient, OkovisionApiError
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# ── Compatibilité HA recorder API ─────────────────────────────────────────────

# Classe de convertisseur HA par unité ; None pour les unités sans conversion
# (EUR, cycles, DJU, EUR/kg…).
_UNIT_CLASSES: dict[str, str] = {
    "kWh": "energy",
    "kg":  "mass",
    "°C":  "temperature",
    "%":   "unitless",
}


def _unit_class_kwargs(unit: str | None) -> dict[str, str | None]:
    """Champ `unit_class` des métadonnées, si la version de HA le connaît.

    Exigé par les versions récentes de HA : sans lui, l'ajout de statistiques
    lève « Statistics metadata must specify unit_class ».
    """
    if "unit_class" not in getattr(StatisticMetaData, "__annotations__", {}):
        return {}
    return {"unit_class": _UNIT_CLASSES.get(unit)}


try:
    from homeassistant.components.recorder.statistics import (
        StatisticData,
        StatisticMeanType,
        StatisticMetaData,
        async_add_external_statistics,
        async_import_statistics,
    )

    def _make_metadata(
        statistic_id: str, source: str, name: str,
        unit: str | None, has_mean: bool, has_sum: bool,
    ) -> StatisticMetaData:
        return StatisticMetaData(
            statistic_id=statistic_id,
            source=source,
            name=name,
            unit_of_measurement=unit,
            mean_type=StatisticMeanType.ARITHMETIC if has_mean else StatisticMeanType.NONE,
            has_sum=has_sum,
            **_unit_class_kwargs(unit),
        )

except ImportError:
    from homeassistant.components.recorder.models import (  # type: ignore[no-redef]
        StatisticData,
        StatisticMetaData,
    )
    from homeassistant.components.recorder.statistics import (  # type: ignore[no-redef]
        async_add_external_statistics,
        async_import_statistics,
    )

    def _make_metadata(  # type: ignore[misc]
        statistic_id: str, source: str, name: str,
        unit: str | None, has_mean: bool, has_sum: bool,
    ) -> Any:
        return StatisticMetaData(
            statistic_id=statistic_id,
            source=source,
            name=name,
            unit_of_measurement=unit,
            has_mean=has_mean,
            has_sum=has_sum,
        )


# ── A) Statistiques EXTERNES (source=DOMAIN) ──────────────────────────────────
# cumul_kwh et cumul_cout_eur pour le tableau Énergie HA.
# cumul_kg pour les graphes de consommation de pellets : contrairement au
# sensor « Hier – Consommation pellets » (publié le lendemain, donc compté sur
# J+1 par les statistiques), la statistique externe est datée du jour J.

EXTERNAL_STATS_CONFIG: list[dict[str, Any]] = [
    {
        "entity_key": "cumul_kwh",
        "api_key":    "cumul_kwh",
        "name":       "OkoVision – Énergie cumulée",
        "unit":       UnitOfEnergy.KILO_WATT_HOUR,
        "has_sum":    True,
        "has_mean":   False,
    },
    {
        # Coût cumulé – valeur directe depuis l'API (champ cumul_cout)
        "entity_key": "cumul_cout_eur",
        "api_key":    "cumul_cout",
        "name":       "OkoVision – Coût cumulé chauffage",
        "unit":       "EUR",
        "has_sum":    True,
        "has_mean":   False,
    },
    {
        # Pellets cumulés – variation journalière = consommation du jour J
        "entity_key": "cumul_kg",
        "api_key":    "cumul_kg",
        "name":       "OkoVision – Pellets cumulés",
        "unit":       UnitOfMass.KILOGRAMS,
        "has_sum":    True,
        "has_mean":   False,
    },
]

# Alias utilisé par coordinator.py
STATISTICS_CONFIG = EXTERNAL_STATS_CONFIG


# ── B) Statistiques RECORDER – sensors journaliers (crénelage) ────────────────
# 00:00 → 0 (reset), 05:00 → valeur J-1

RECORDER_DAILY_CONFIG: list[dict[str, Any]] = [
    {"key": "conso_kwh",    "unit": UnitOfEnergy.KILO_WATT_HOUR, "is_total": True},
    {"key": "conso_kg",     "unit": UnitOfMass.KILOGRAMS,         "is_total": True},
    {"key": "conso_ecs_kg", "unit": UnitOfMass.KILOGRAMS,         "is_total": True},
    {"key": "nb_cycle",     "unit": "cycles",                     "is_total": True},
    {"key": "dju",          "unit": "DJU",                        "is_total": False},
]

# ── C) Statistiques RECORDER – sensors cumulatifs (courbe progressive) ────────
# Une entrée par jour à minuit, mean = valeur cumulative absolue.

RECORDER_CUMUL_CONFIG: list[dict[str, Any]] = [
    {"key": "cumul_kwh",      "api_key": "cumul_kwh",   "unit": UnitOfEnergy.KILO_WATT_HOUR, "calc": False},
    {"key": "cumul_kg",       "api_key": "cumul_kg",    "unit": UnitOfMass.KILOGRAMS,         "calc": False},
    {"key": "cumul_cycle",    "api_key": "cumul_cycle", "unit": "cycles",                     "calc": False},
    {"key": "cumul_cout_eur", "api_key": "cumul_cout",    "unit": "EUR",                        "calc": False},
]

# ── D) Statistiques RECORDER – températures (interpolation douce) ─────────────

RECORDER_TEMP_CONFIG: list[dict[str, Any]] = [
    {"key": "tc_ext_max", "unit": UnitOfTemperature.CELSIUS},
    {"key": "tc_ext_min", "unit": UnitOfTemperature.CELSIUS},
]

# ── E) Statistiques RECORDER – snapshot quotidien (silo, cendrier, prix) ───────
# Une entrée par jour à minuit, mean = valeur de fin de journée.
# Sources : action=monthly (champs dédiés) + action=today (structure imbriquée).

RECORDER_SNAPSHOT_CONFIG: list[dict[str, Any]] = [
    {"key": "silo_remains_kg",   "api_key": "silo_pellets_restants",          "unit": UnitOfMass.KILOGRAMS},
    {"key": "silo_percent",      "api_key": "silo_niveau",                    "unit": "%"},
    {"key": "ashtray_remains_kg","api_key": "cendrier_capacite_restante",     "unit": UnitOfMass.KILOGRAMS},
    {"key": "ashtray_percent",   "api_key": "cendrier_niveau_de_remplissage", "unit": "%"},
    {"key": "prix_kg",           "api_key": "prix_kg",                        "unit": "EUR/kg"},
    {"key": "prix_kwh",          "api_key": "prix_kwh",                       "unit": "EUR/kWh"},
]


# ── Push automatique J-1 (appelé par DailyCoordinator) ────────────────────────

async def async_push_daily_stats(
    hass: HomeAssistant,
    daily_data: dict[str, Any],
) -> None:
    """Pousse les statistiques externes (cumul_kwh, cumul_cout_eur, cumul_kg) pour J-1.

    Appelée automatiquement après chaque fetch réussi du DailyCoordinator.
    """
    ref_date = daily_data.get("date")
    if not ref_date:
        return

    tz    = dt_util.get_default_time_zone()
    start = datetime.combine(ref_date, time.min).replace(tzinfo=tz)

    for cfg in EXTERNAL_STATS_CONFIG:
        entity_key = cfg["entity_key"]

        try:
            # Le coordinator stocke les valeurs sous entity_key (ex: "cumul_cout_eur")
            raw = daily_data.get(entity_key)

            if raw is None:
                continue

            value    = float(raw)
            metadata = _make_metadata(
                statistic_id=f"{DOMAIN}:{entity_key}",
                source=DOMAIN,
                name=cfg["name"],
                unit=cfg["unit"],
                has_mean=cfg["has_mean"],
                has_sum=cfg["has_sum"],
            )
            stat = StatisticData(start=start, state=value, sum=value)
            async_add_external_statistics(hass, metadata, [stat])

        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("OkoVision push_daily_stats '%s' en échec : %s", entity_key, err)


# ── Service import_history ─────────────────────────────────────────────────────

async def async_import_history(
    hass: HomeAssistant,
    client: OkovisionApiClient,
    entry_id: str,
    years: int = 4,
) -> dict[str, int]:
    """Backfill 4 ans d'historique dans le recorder HA.

    - Externes   : okovision:cumul_kwh, okovision:cumul_cout_eur, okovision:cumul_kg
    - Recorder   : crénelage (conso_*, nb_cycle, dju), courbe (cumul_*), températures
    """
    tz         = dt_util.get_default_time_zone()
    today      = date.today()
    end_date   = today - timedelta(days=1)
    start_date = date(today.year - years, today.month, 1)

    _LOGGER.info(
        "OkoVision import_history : démarrage %s → %s (%d an(s))",
        start_date, end_date, years,
    )

    # ── 1. Collecte mensuelle ──────────────────────────────────────────────────
    all_days: dict[str, dict[str, Any]] = {}
    current = start_date
    total_months = (
        (end_date.year  - start_date.year)  * 12
        + (end_date.month - start_date.month) + 1
    )
    fetched = 0

    while current <= end_date:
        try:
            monthly = await client.async_get_monthly(current.month, current.year)
            for day in monthly.get("days", []):
                if day.get("date"):
                    all_days[day["date"]] = day
            fetched += 1
            _LOGGER.debug(
                "OkoVision import_history : %02d/%04d ✓ (%d/%d – %d jours)",
                current.month, current.year, fetched, total_months, len(all_days),
            )
        except OkovisionApiError as err:  # noqa: PERF203
            _LOGGER.warning(
                "OkoVision import_history : erreur %02d/%04d – %s (ignoré)",
                current.month, current.year, err,
            )

        await asyncio.sleep(0.2)

        if current.month == 12:
            current = date(current.year + 1, 1, 1)
        else:
            current = date(current.year, current.month + 1, 1)

    if not all_days:
        _LOGGER.warning("OkoVision import_history : aucune donnée reçue depuis l'API")
        return {}

    # ── 1b. Données du jour en cours ──────────────────────────────────────────
    try:
        today_raw = await client.async_get_today()
        today_str = today.isoformat()
        today_day: dict[str, Any] = {"date": today_str}
        for k in ("cumul_kwh", "cumul_kg", "cumul_cycle", "cumul_cout", "prix_kwh",
                  "prix_kg", "conso_kwh", "conso_kg", "conso_ecs_kg", "nb_cycle",
                  "tc_ext_max", "tc_ext_min", "dju"):
            v = today_raw.get(k)
            if v is not None:
                today_day[k] = v
        # Silo et cendrier – structure imbriquée dans action=today
        silo_t    = today_raw.get("silo") or {}
        ashtray_t = today_raw.get("ashtray") or {}
        for api_key, v in (
            ("silo_pellets_restants",          silo_t.get("remains_kg")),
            ("silo_niveau",                    silo_t.get("percent")),
            ("cendrier_capacite_restante",     ashtray_t.get("remains_kg")),
            ("cendrier_niveau_de_remplissage", ashtray_t.get("percent")),
        ):
            if v is not None:
                today_day[api_key] = v
        if len(today_day) > 1:
            all_days[today_str] = today_day
    except OkovisionApiError as err:
        _LOGGER.warning("OkoVision import_history : données live non dispo (%s)", err)

    # ── 1c. Reconstruction de cumul_cout pour les jours sans valeur API ────────
    # action=monthly peut ne pas retourner cumul_cout par jour. On le recalcule
    # comme somme progressive de conso_kwh × prix_kwh, en s'ancrant sur toute
    # valeur réelle présente (fournie par action=daily ou action=today).
    running_cout = 0.0
    for day_str in sorted(all_days.keys()):
        day = all_days[day_str]
        if day.get("cumul_cout") is not None:
            running_cout = float(day["cumul_cout"])          # ancre réelle
        elif day.get("conso_kwh") is not None and day.get("prix_kwh") is not None:
            running_cout = round(
                running_cout + float(day["conso_kwh"]) * float(day["prix_kwh"]), 4
            )
            day["cumul_cout"] = running_cout

    sorted_days = sorted(all_days.values(), key=lambda d: d["date"])

    _LOGGER.info("OkoVision import_history : %d jours – injection…", len(sorted_days))
    summary: dict[str, int] = {}

    # ── 2. Statistiques EXTERNES ──────────────────────────────────────────────
    for cfg in EXTERNAL_STATS_CONFIG:
        entity_key   = cfg["entity_key"]
        api_key      = cfg["api_key"]
        statistic_id = f"{DOMAIN}:{entity_key}"

        metadata = _make_metadata(
            statistic_id=statistic_id,
            source=DOMAIN,
            name=cfg["name"],
            unit=cfg["unit"],
            has_mean=cfg["has_mean"],
            has_sum=cfg["has_sum"],
        )

        statistics: list[Any] = []

        for day in sorted_days:
            try:
                day_date = date.fromisoformat(str(day["date"]))
                start    = datetime.combine(day_date, time.min).replace(tzinfo=tz)
            except (ValueError, TypeError, KeyError):
                continue

            raw = day.get(api_key)
            if raw is None:
                continue
            try:
                value = float(raw)
            except (ValueError, TypeError):
                continue
            statistics.append(StatisticData(start=start, state=value, sum=value))

        if statistics:
            try:
                async_add_external_statistics(hass, metadata, statistics)
                summary[entity_key] = len(statistics)
                _LOGGER.info(
                    "OkoVision import ✓ [ext] %-18s → %4d pts | dernier=%.2f %s",
                    entity_key, len(statistics), statistics[-1].sum, cfg["unit"],
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("OkoVision import ✗ [ext] '%s' → %s", entity_key, err)

    # ── 3. Résolution entity_id via entity registry ────────────────────────────
    from homeassistant.helpers import entity_registry as er  # noqa: PLC0415

    registry   = er.async_get(hass)
    entity_map: dict[str, str] = {}
    for er_entry in er.async_entries_for_config_entry(registry, entry_id):
        uid = er_entry.unique_id or ""
        if uid.startswith(f"{entry_id}_"):
            entity_map[uid[len(f"{entry_id}_"):]] = er_entry.entity_id

    if not entity_map:
        _LOGGER.warning(
            "OkoVision import_history : aucune entité trouvée (entry_id=%s) "
            "– import recorder ignoré, relancer après redémarrage HA",
            entry_id,
        )
        return summary

    # ── 4. Sensors journaliers – crénelage (00:00→0, 05:00→valeur J-1) ────────
    for cfg in RECORDER_DAILY_CONFIG:
        key       = cfg["key"]
        is_total  = cfg["is_total"]
        entity_id = entity_map.get(key)
        if not entity_id:
            _LOGGER.debug("OkoVision import : entité '%s' introuvable, ignoré", key)
            continue

        metadata = _make_metadata(
            statistic_id=entity_id, source="recorder", name=entity_id,
            unit=cfg["unit"], has_mean=not is_total, has_sum=is_total,
        )
        statistics = []

        for day in sorted_days:
            try:
                day_date = date.fromisoformat(str(day["date"]))
            except (ValueError, TypeError, KeyError):
                continue
            raw = day.get(key)
            if raw is None:
                continue
            try:
                value = float(raw)
            except (ValueError, TypeError):
                continue

            next_day = day_date + timedelta(days=1)
            midnight = datetime.combine(next_day, time(0, 0)).replace(tzinfo=tz)
            five_am  = datetime.combine(next_day, time(5, 0)).replace(tzinfo=tz)

            if is_total:
                statistics.append(StatisticData(start=midnight, state=0.0,   sum=0.0,   last_reset=midnight))
                statistics.append(StatisticData(start=five_am,  state=value, sum=value, last_reset=midnight))
            else:
                statistics.append(StatisticData(start=midnight, mean=0.0))
                statistics.append(StatisticData(start=five_am,  mean=value))

        if statistics:
            try:
                async_import_statistics(hass, metadata, statistics)
                summary[f"recorder_{key}"] = len(statistics) // 2
                _LOGGER.info(
                    "OkoVision import ✓ [rec] %-18s → %4d jours | %s",
                    key, len(statistics) // 2, entity_id,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("OkoVision import ✗ [rec] '%s' → %s", key, err)

    # ── 5. Sensors cumulatifs – courbe progressive (mean par jour) ─────────────
    for cfg in RECORDER_CUMUL_CONFIG:
        key       = cfg["key"]
        entity_id = entity_map.get(key)
        if not entity_id:
            _LOGGER.debug("OkoVision import : entité '%s' introuvable, ignoré", key)
            continue

        metadata = _make_metadata(
            statistic_id=entity_id, source="recorder", name=entity_id,
            unit=cfg["unit"], has_mean=True, has_sum=False,
        )
        statistics = []

        for day in sorted_days:
            try:
                day_date = date.fromisoformat(str(day["date"]))
                midnight = datetime.combine(day_date, time.min).replace(tzinfo=tz)
            except (ValueError, TypeError, KeyError):
                continue

            raw   = day.get(cfg["api_key"])
            value = float(raw) if raw is not None else None

            if value is None:
                continue
            statistics.append(StatisticData(start=midnight, mean=value))

        if statistics:
            try:
                async_import_statistics(hass, metadata, statistics)
                summary[f"recorder_{key}"] = len(statistics)
                _LOGGER.info(
                    "OkoVision import ✓ [rec] %-18s → %4d jours | %s",
                    key, len(statistics), entity_id,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("OkoVision import ✗ [rec] '%s' → %s", key, err)

    # ── 6. Températures – un point par jour à minuit ──────────────────────────
    # Un seul StatisticData par jour à minuit avec la valeur de l'API.
    # L'ancienne logique "interpolation douce" (2 points : minuit J+1 + 5h J+1)
    # créait un effet d'escalier visible dans le graphe HA.
    for cfg in RECORDER_TEMP_CONFIG:
        key       = cfg["key"]
        entity_id = entity_map.get(key)
        if not entity_id:
            _LOGGER.debug("OkoVision import : entité '%s' introuvable, ignoré", key)
            continue

        metadata = _make_metadata(
            statistic_id=entity_id, source="recorder", name=entity_id,
            unit=cfg["unit"], has_mean=True, has_sum=False,
        )
        statistics = []

        for day in sorted_days:
            try:
                day_date = date.fromisoformat(str(day["date"]))
                midnight = datetime.combine(day_date, time.min).replace(tzinfo=tz)
            except (ValueError, TypeError, KeyError):
                continue
            raw = day.get(key)
            if raw is None:
                continue
            try:
                value = float(raw)
            except (ValueError, TypeError):
                continue
            statistics.append(StatisticData(start=midnight, mean=value))

        if statistics:
            try:
                async_import_statistics(hass, metadata, statistics)
                summary[f"recorder_{key}"] = len(statistics)
                _LOGGER.info(
                    "OkoVision import ✓ [rec] %-18s → %4d jours | %s",
                    key, len(statistics), entity_id,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("OkoVision import ✗ [rec] '%s' → %s", key, err)

    # ── 7. Snapshot quotidien – silo, cendrier, prix (mean par jour) ─────────────
    for cfg in RECORDER_SNAPSHOT_CONFIG:
        key       = cfg["key"]
        api_key   = cfg["api_key"]
        entity_id = entity_map.get(key)
        if not entity_id:
            _LOGGER.debug("OkoVision import : entité '%s' introuvable, ignoré", key)
            continue

        metadata = _make_metadata(
            statistic_id=entity_id, source="recorder", name=entity_id,
            unit=cfg["unit"], has_mean=True, has_sum=False,
        )
        statistics = []

        for day in sorted_days:
            try:
                day_date = date.fromisoformat(str(day["date"]))
                midnight = datetime.combine(day_date, time.min).replace(tzinfo=tz)
            except (ValueError, TypeError, KeyError):
                continue

            raw = day.get(api_key)
            if raw is None:
                continue
            try:
                value = float(raw)
            except (ValueError, TypeError):
                continue
            statistics.append(StatisticData(start=midnight, mean=value))

        if statistics:
            try:
                async_import_statistics(hass, metadata, statistics)
                summary[f"recorder_{key}"] = len(statistics)
                _LOGGER.info(
                    "OkoVision import ✓ [rec] %-22s → %4d jours | %s",
                    key, len(statistics), entity_id,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("OkoVision import ✗ [rec] '%s' → %s", key, err)

    _LOGGER.info("OkoVision import_history : terminé – %d séries injectées", len(summary))
    return summary


# ── Service reset_history ──────────────────────────────────────────────────────

async def async_reset_history(
    hass: HomeAssistant,
    entry_id: str,
) -> int:
    """Supprime toutes les statistiques OkoVision (externes + recorder entities).

    Interroge le recorder pour obtenir la liste exhaustive des statistic_ids
    réellement présents en base (capture les anciens IDs d'imports précédents,
    les entités renommées, etc.), au lieu de déduire la liste depuis le registre.
    """
    import asyncio  # noqa: PLC0415
    from homeassistant.helpers.recorder import get_instance  # noqa: PLC0415
    from homeassistant.components.recorder.statistics import (  # noqa: PLC0415
        async_list_statistic_ids,
    )

    # ── 1. Tous les statistic_ids OkoVision présents en base ──────────────────
    # Filtre par préfixe : statistiques externes (okovision:*) + entités HA
    # (sensor.okovision_*, binary_sensor.okovision_*)
    try:
        all_stats = await async_list_statistic_ids(hass)
        db_ids = [
            s["statistic_id"] for s in all_stats
            if (
                s["statistic_id"].startswith(f"{DOMAIN}:")
                or s["statistic_id"].startswith(f"sensor.{DOMAIN}_")
                or s["statistic_id"].startswith(f"binary_sensor.{DOMAIN}_")
            )
        ]
        _LOGGER.debug("OkoVision reset_history : %d IDs trouvés en base", len(db_ids))
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning(
            "OkoVision reset_history : impossible de lister les stats en base (%s), "
            "utilisation du registre comme fallback", err,
        )
        db_ids = []

    # ── 2. Fallback : registre d'entités + stats externes connues ─────────────
    # Garantit que les entités courantes sont toujours incluses même si
    # async_list_statistic_ids ne les retourne pas encore (pas encore de données).
    from homeassistant.helpers import entity_registry as er  # noqa: PLC0415

    ext_ids    = [f"{DOMAIN}:{cfg['entity_key']}" for cfg in EXTERNAL_STATS_CONFIG]
    registry   = er.async_get(hass)
    entity_ids = [e.entity_id for e in er.async_entries_for_config_entry(registry, entry_id)]
    fallback_ids = [*ext_ids, *entity_ids]

    # Union des deux sources, sans doublon
    all_ids = list(dict.fromkeys([*db_ids, *fallback_ids]))

    if not all_ids:
        _LOGGER.info("OkoVision reset_history : aucune statistique à supprimer")
        return 0

    # ── 3. Suppression via Recorder.async_clear_statistics ────────────────────
    try:
        instance = get_instance(hass)
        loop     = asyncio.get_running_loop()
        done: asyncio.Future[None] = loop.create_future()

        def _on_done() -> None:
            loop.call_soon_threadsafe(done.set_result, None)

        instance.async_clear_statistics(all_ids, on_done=_on_done)
        await done

    except Exception as err:  # noqa: BLE001
        _LOGGER.error(
            "OkoVision reset_history : échec suppression – %s: %s",
            type(err).__name__, err,
            exc_info=True,
        )
        raise

    _LOGGER.info(
        "OkoVision reset_history : statistiques supprimées "
        "(%d IDs : %d base + %d registre après dédup)",
        len(all_ids), len(db_ids), len(fallback_ids),
    )

    # ── 4. Purge des états (table states) ─────────────────────────────────────
    # async_clear_statistics ne touche que les tables de statistiques long-terme.
    # Les valeurs enregistrées par le coordinator (polling temps réel) sont dans
    # la table des états et persistent sans cette étape.
    # recorder.purge_entities avec keep_days=0 vide intégralement cette table
    # pour les entités concernées.
    if entity_ids:
        try:
            await hass.services.async_call(
                "recorder",
                "purge_entities",
                {"entity_id": entity_ids, "keep_days": 0},
                blocking=True,
            )
            _LOGGER.info(
                "OkoVision reset_history : états purgés pour %d entités",
                len(entity_ids),
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "OkoVision reset_history : purge des états échouée (%s: %s) – "
                "les valeurs temps réel peuvent persister dans l'historique",
                type(err).__name__, err,
            )

    return len(all_ids)
