"""FastMCP entrypoint для atomno-mcp-fns-check.

Регистрирует 7 тулзов (SPEC v0.1 §4.1, актуализировано после
миграции в PRODUCTS/ATOMNO/):

    Главный агрегатор:
        * check_contractor — полная проверка по одному идентификатору
          (ИНН или ОГРН), детерминированный вердикт и рекомендации.

    Гранулярные тулзы (для случаев, когда агент хочет только часть картины):
        * check_inn              — базовая карточка по ИНН.
        * check_ogrn             — базовая карточка по ОГРН/ОГРНИП.
        * get_legal_status       — жизненный статус с обогащением через ЕФРСБ.
        * get_okveds             — ОКВЭД с расшифровкой по справочнику ОКВЭД-2.
        * get_directors_history  — текущий руководитель + история (по мере
                                   подгрузки Open Data ЕГРЮЛ).
        * check_for_red_flags    — 7 проверок риска (4 базовых + 3 расширенных).

Сервис-контекст (`ServiceContext`) создаётся лениво при первом вызове, общий
на жизненный цикл процесса. Закрытие httpx-клиентов и SQLite — через
`atexit`-хук.
"""

from __future__ import annotations

import argparse
import asyncio
import atexit
import logging
import os
from typing import Annotated, Any

from fastmcp import FastMCP
from pydantic import Field

from . import __version__
from .context import ServiceContext
from .errors import McpFnsError
from .paths import resolve_cache_db_path
from .tools import check_contractor as _check_contractor_impl
from .tools import check_for_red_flags as _check_for_red_flags_impl
from .tools import check_individual_bankruptcy as _check_individual_bankruptcy_impl
from .tools import check_inn as _check_inn_impl
from .tools import check_ogrn as _check_ogrn_impl
from .tools import get_directors_history as _get_directors_history_impl
from .tools import get_legal_status as _get_legal_status_impl
from .tools import get_okveds as _get_okveds_impl

logger = logging.getLogger("atomno_mcp_fns_check")

mcp: FastMCP = FastMCP(
    name="atomno-mcp-fns-check",
    instructions=(
        "Сервер для проверки российских контрагентов через открытые данные ФНС. "
        "Главный тул — check_contractor(identifier): агрегирует карточку ЕГРЮЛ, "
        "жизненный статус с обогащением из ЕФРСБ, 7 проверок риска (массовые "
        "адреса/руководители, дисквалификация, банкротство, налоговые долги, "
        "исполнительные производства, арбитражные дела) и возвращает "
        "детерминированный вердикт плюс список рекомендаций. Гранулярные тулзы "
        "(check_inn, check_ogrn, get_legal_status, get_okveds, "
        "get_directors_history, check_for_red_flags) доступны для точечных "
        "запросов. Источники — публичные: egrul.nalog.ru, bankrot.fedresurs.ru, "
        "открытые данные ФНС (налоговые долги, массовые адреса и руководители, "
        "дисквалифицированные лица), fssp.gov.ru, kad.arbitr.ru."
    ),
)

_ctx: ServiceContext | None = None
_ctx_lock = asyncio.Lock()


async def _get_ctx() -> ServiceContext:
    global _ctx
    if _ctx is not None:
        return _ctx
    async with _ctx_lock:
        if _ctx is None:
            ctx = ServiceContext.from_env()
            await ctx.__aenter__()
            _ctx = ctx
            atexit.register(_close_ctx_atexit)
    assert _ctx is not None
    return _ctx


def _close_ctx_atexit() -> None:
    if _ctx is None:
        return
    try:
        loop = asyncio.new_event_loop()
        loop.run_until_complete(_ctx.__aexit__(None, None, None))
        loop.close()
    except Exception:  # pragma: no cover - best-effort cleanup
        pass


def _err(exc: McpFnsError) -> dict[str, Any]:
    return exc.to_dict()


@mcp.tool()
async def ping() -> dict[str, Any]:
    """Диагностический тул: проверяет, что сервер запущен и доступен."""
    return {
        "ok": True,
        "service": "atomno-mcp-fns-check",
        "version": __version__,
        "cache_db": _cache_db_path(),
    }


@mcp.tool()
async def check_contractor(
    identifier: str,
    include_extended_risks: bool = True,
    lawsuits_threshold_rub: float = 1_000_000.0,
) -> dict[str, Any]:
    """Главный тул: полная проверка контрагента по одному идентификатору.

    Принимает ИНН (10 цифр — юр.лицо, 12 — ИП/физлицо) или ОГРН
    (13 цифр — юр.лицо, 15 — ИП). Тип определяется строго по длине и
    контрольной цифре.

    Собирает полную картину из публичных источников ФНС и связанных:
      * egrul.nalog.ru      — базовая карточка (наименование, руководитель,
                              адрес, ОКВЭД, статус).
      * bankrot.fedresurs.ru (ЕФРСБ) — активные дела о банкротстве.
      * Открытые данные ФНС (набор «debtam») — налоговые долги.
      * fssp.gov.ru         — открытые исполнительные производства.
      * kad.arbitr.ru       — активные арбитражные дела как ответчика.
      * service.nalog.ru + локальные выгрузки открытых данных ФНС —
                              дисквалифицированные руководители, массовые
                              адреса, массовые руководители.

    Возвращает агрегированный отчёт:
      * `card`                 — CounterpartyCard с базовыми полями.
      * `legal_status`         — жизненный статус (active/bankruptcy/...).
      * `risks`                — до 7 проверок риска со scoring 0..100.
      * `verdict_action`       — детерминированный вердикт:
          - `safe_to_proceed`                 — препятствий не найдено.
          - `manual_review_required`          — medium-риски или часть
                                                источников не ответила.
          - `high_risk_do_not_proceed`        — высокий риск / банкротство /
                                                дисквалифицированный директор.
          - `impossible_contractor_defunct`   — контрагент ликвидирован или
                                                исключён из ЕГРЮЛ.
      * `verdict_reason_ru`    — краткое обоснование вердикта на русском.
      * `recommendations`      — детерминированный список рекомендаций
                                 (по таблице FlagCode → рекомендация).
      * `sources`              — метаданные каких источников опрошено.
      * `tier`                 — всегда "open" для этого open-source клиента
                                 (значения "free"/"pro" — для hosted-бэка).

    Поведение при сбоях источников:
      * Если ЕГРЮЛ недоступен — поднимается SourceUnavailableError
        (базовая карточка — единственный blocking-источник).
      * Сбои остальных источников (ЕФРСБ/ФССП/КАД/реестры открытых данных)
        складываются в `risks.errors[]` и НЕ валят общий отчёт.
      * Если хотя бы одна проверка не отработала, вердикт становится
        `manual_review_required`: «можно работать» выдаётся только когда
        ответили все 7 проверок и ни одна не нашла риска.

    Args:
        identifier: ИНН (10/12 цифр) или ОГРН/ОГРНИП (13/15 цифр).
            Пример: '7707083893' (Сбербанк) или '1027700132195'.
        include_extended_risks: Запускать ли 3 расширенные проверки
            (налоговые долги из открытых данных ФНС, ФССП, КАД).
            По умолчанию True.
        lawsuits_threshold_rub: Порог фильтрации арбитражных дел в рублях.
            По умолчанию 1 000 000 ₽ — отсекает мелкие споры.
    """
    try:
        ctx = await _get_ctx()
        report = await _check_contractor_impl(
            ctx,
            identifier,
            include_extended_risks=include_extended_risks,
            lawsuits_threshold_rub=lawsuits_threshold_rub,
        )
        return report.model_dump(mode="json")
    except McpFnsError as exc:
        return _err(exc)


@mcp.tool()
async def check_inn(inn: str, include_extended: bool = False) -> dict[str, Any]:
    """Полная карточка контрагента по ИНН (10 цифр — юр.лицо, 12 — ИП).

    Args:
        inn: ИНН контрагента. Пример: '7707083893' (Сбербанк).
        include_extended: зарезервировано для S2.x (Прозрачный бизнес).
    """
    try:
        ctx = await _get_ctx()
        card = await _check_inn_impl(ctx, inn, include_extended=include_extended)
        return card.model_dump(mode="json")
    except McpFnsError as exc:
        return _err(exc)


@mcp.tool()
async def check_ogrn(
    ogrn: Annotated[
        str,
        Field(description=(
            "Регистрационный номер строкой. ОГРН юридического лица — 13 цифр, "
            "ОГРНИП предпринимателя — 15 цифр."
        )),
    ],
    include_extended: Annotated[
        bool,
        Field(description=(
            "Не меняет состав карточки. Оставьте false."
        )),
    ] = False,
) -> dict[str, Any]:
    """Получить базовую карточку компании или ИП из ЕГРЮЛ/ЕГРИП по ОГРН или ОГРНИП.

    Это запрос на чтение. Карточка содержит название, ИНН, статус и доступные
    регистрационные сведения. Поля зависят от ответа ФНС. Для базовой карточки по ИНН
    используйте check_inn, для проверки рисков — check_contractor. Параметр
    include_extended оставлен для совместимости и не расширяет карточку.
    """
    try:
        ctx = await _get_ctx()
        card = await _check_ogrn_impl(ctx, ogrn, include_extended=include_extended)
        return card.model_dump(mode="json")
    except McpFnsError as exc:
        return _err(exc)


@mcp.tool()
async def get_legal_status(
    inn: Annotated[
        str | None,
        Field(description=(
            "ИНН строкой, 10 цифр для компании или 12 для ИП. При наличии ИНН поиск "
            "выполняется по нему."
        )),
    ] = None,
    ogrn: Annotated[
        str | None,
        Field(description=(
            "ОГРН компании (13 цифр) или ОГРНИП ИП (15 цифр) строкой. Передайте, "
            "если ИНН неизвестен."
        )),
    ] = None,
) -> dict[str, Any]:
    """Узнать статус регистрации компании или ИП по ЕГРЮЛ/ЕГРИП, например действует ли
    организация или ликвидирована.

    Передайте ИНН или ОГРН/ОГРНИП. Если переданы оба, поиск выполняется по ИНН. Запрос на
    чтение возвращает status, sources_checked, warnings и checked_at. Для действующего
    юрлица инструмент проверяет банкротство в ЕФРСБ, когда источник доступен. Судить об
    этой проверке следует по sources_checked и warnings. Для проверки других рисков
    используйте check_contractor.
    """
    try:
        ctx = await _get_ctx()
        report = await _get_legal_status_impl(
            inn=inn, ogrn=ogrn, egrul=ctx.egrul, efrsb=ctx.efrsb
        )
        return report.model_dump(mode="json")
    except McpFnsError as exc:
        return _err(exc)


@mcp.tool()
async def get_okveds(
    inn: Annotated[
        str | None,
        Field(description=(
            "ИНН строкой, 10 цифр для компании или 12 для ИП. При наличии ИНН поиск "
            "выполняется по нему."
        )),
    ] = None,
    ogrn: Annotated[
        str | None,
        Field(description=(
            "ОГРН компании (13 цифр) или ОГРНИП ИП (15 цифр) строкой. Передайте, "
            "если ИНН неизвестен."
        )),
    ] = None,
    include_history: Annotated[
        bool,
        Field(description=(
            "Оставьте false. При true инструмент добавит предупреждение о "
            "недоступности истории."
        )),
    ] = False,
) -> dict[str, Any]:
    """Узнать основной код деятельности компании или ИП и его расшифровку по ОКВЭД-2.

    Передайте ИНН или ОГРН/ОГРНИП. Если переданы оба, поиск выполняется по ИНН. Запрос на
    чтение использует данные ФНС. В этой версии доступны только сведения об основном
    коде, когда его вернул источник. Пустой main_okved и warnings означают, что код
    получить не удалось. Дополнительные коды и история изменений этим запросом не
    извлекаются.
    """
    try:
        ctx = await _get_ctx()
        report = await _get_okveds_impl(
            ctx, inn=inn, ogrn=ogrn, include_history=include_history
        )
        return report.model_dump(mode="json")
    except McpFnsError as exc:
        return _err(exc)


@mcp.tool()
async def get_directors_history(
    inn: str,
    include_founders: bool = True,
    depth_years: int = 10,
) -> dict[str, Any]:
    """История смены руководителей и учредителей по ИНН.

    На стадии S3 возвращает только текущего руководителя из egrul.nalog.ru
    плюс предупреждение о неполноте данных. Полная история (с датами
    назначения/увольнения) появится на стадии S5 после загрузки Open Data
    slice ЕГРЮЛ.

    Args:
        inn: ИНН контрагента (10 или 12 цифр).
        include_founders: на S3 не используется (ЕГРЮЛ-search не отдаёт учредителей).
        depth_years: на S3 не используется (история пока без дат).
    """
    try:
        ctx = await _get_ctx()
        report = await _get_directors_history_impl(ctx, inn)
        return report.model_dump(mode="json")
    except McpFnsError as exc:
        return _err(exc)


@mcp.tool()
async def check_for_red_flags(
    inn: str,
    include_extended: bool = True,
    lawsuits_threshold_rub: float = 1_000_000.0,
) -> dict[str, Any]:
    """Агрегированный риск-чек по контрагенту (7 проверок, SPEC §3.5).

    Базовые 4 проверки (всегда):
      * `mass_address` — массовый юр.адрес ФНС;
      * `mass_director` — массовый руководитель (≥10 действующих компаний);
      * `disqualified_director` — руководитель в реестре дисквалифицированных;
      * `bankruptcy_records` — активные дела в ЕФРСБ.

    Расширенные 3 проверки (`include_extended=True`):
      * `tax_debts` — задолженность по налогам из открытых данных ФНС
        (набор «debtam»);
      * `enforcement_proceedings` — открытые исп.производства (Банк данных ФССП);
      * `active_lawsuits` — активные арбитражные дела где контрагент ответчик
        (КАД), фильтр по сумме иска через `lawsuits_threshold_rub`.

    Любая внешняя проверка может вернуть ошибку (CAPTCHA, 5xx, timeout) — она
    попадёт в `errors[]` и не сорвёт остальные проверки. Пустой `flags[]` сам
    по себе не означает «чисто»: смотрите `coverage` — сколько проверок реально
    ответило.

    Args:
        inn: ИНН контрагента (10 или 12 цифр).
        include_extended: запускать ли расширенные 3 проверки. По умолчанию True.
        lawsuits_threshold_rub: порог фильтра арбитражных дел в рублях.
            По умолчанию 1 000 000 ₽ (отсечь мелкие споры).
    """
    try:
        ctx = await _get_ctx()
        report = await _check_for_red_flags_impl(
            ctx,
            inn,
            include_extended=include_extended,
            lawsuits_threshold_rub=lawsuits_threshold_rub,
        )
        return report.model_dump(mode="json")
    except McpFnsError as exc:
        return _err(exc)


@mcp.tool()
async def check_individual_bankruptcy(
    fio: str,
    birth_date: str,
    snils: str | None = None,
) -> dict[str, Any]:
    """Проверка банкротства физического лица в ЕФРСБ по ФИО и дате рождения.

    Ищет активные процедуры банкротства гражданина в публичном реестре
    bankrot.fedresurs.ru. Для уточнения однофамильцев можно передать СНИЛС.

    Возвращает:
      * `has_active_bankruptcy` — найдено ли хотя бы одно активное дело;
      * `active_cases[]` — номера дел, стадии, match_confidence;
      * `query_hash` — анонимный ID запроса (без plain-text ПДн в логах);
      * `warnings[]` — antibot/неоднозначные совпадения;
      * `disclaimer_ru` — правовая оговорка.

    Args:
        fio: ФИО полностью, кириллица. Пример: 'Иванов Иван Иванович'.
        birth_date: Дата рождения 'YYYY-MM-DD' или 'dd.mm.yyyy'.
        snils: Опционально — СНИЛС (11 цифр) для disambiguation однофамильцев.
    """
    try:
        ctx = await _get_ctx()
        report = await _check_individual_bankruptcy_impl(
            fio=fio,
            birth_date=birth_date,
            snils=snils,
            efrsb=ctx.efrsb,
        )
        return report.model_dump(mode="json")
    except McpFnsError as exc:
        return _err(exc)


def _cache_db_path() -> str:
    return resolve_cache_db_path()


# Список транспортов FastMCP, которые мы допускаем в публичном CLI. Он
# совпадает с `fastmcp.server.server.Transport`-literal; хардкодим здесь,
# чтобы не зависеть от внутренних символов fastmcp (стабильный публичный
# контракт остаётся за `FastMCP.run(transport=...)`).
_SUPPORTED_TRANSPORTS = ("stdio", "http", "sse", "streamable-http")
_DEFAULT_TRANSPORT = "stdio"
_DEFAULT_HTTP_HOST = "127.0.0.1"
_DEFAULT_HTTP_PORT = 8000
_VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="atomno-mcp-fns-check",
        description=(
            "MCP-сервер для проверки российских контрагентов через открытые данные ФНС "
            "(ЕГРЮЛ/ЕГРИП, ЕФРСБ, открытые данные ФНС по долгам и реестрам, ФССП, КАД). "
            "7 тулзов: check_contractor (главный агрегатор) + 6 granular + "
        "check_individual_bankruptcy (физлица по ФИО). "
            "По умолчанию запускается по MCP stdio-транспорту для интеграции с Cursor, "
            "Claude Desktop, Claude Code и другими MCP-клиентами."
        ),
        epilog=(
            "Примеры:\n"
            "  atomno-mcp-fns-check                      # запуск для MCP-клиента через stdio\n"
            "  atomno-mcp-fns-check --transport http --port 8000\n"
            "  atomno-mcp-fns-check --log-level DEBUG\n"
            "\n"
            "Переменные окружения:\n"
            "  MCP_FNS_CACHE_DB   — путь к SQLite-файлу кэша ответов ЕГРЮЛ (TTL 168h).\n"
            "  MCP_FNS_LOG_LEVEL  — уровень логирования (перекрывается флагом --log-level).\n"
            "\n"
            "Документация: https://github.com/atomno-mcp/mcp-fns-check"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version",
        "-V",
        action="version",
        version=f"atomno-mcp-fns-check {__version__}",
        help="показать версию пакета и выйти",
    )
    parser.add_argument(
        "--transport",
        "-t",
        choices=_SUPPORTED_TRANSPORTS,
        default=_DEFAULT_TRANSPORT,
        help=(
            f"MCP-транспорт (по умолчанию: {_DEFAULT_TRANSPORT}). "
            "stdio — для локальных MCP-клиентов; http/sse/streamable-http — для сетевых."
        ),
    )
    parser.add_argument(
        "--host",
        default=_DEFAULT_HTTP_HOST,
        help=(
            f"Хост для http/sse/streamable-http транспортов (по умолчанию: {_DEFAULT_HTTP_HOST}). "
            "Игнорируется для stdio."
        ),
    )
    parser.add_argument(
        "--port",
        type=int,
        default=_DEFAULT_HTTP_PORT,
        help=(
            f"Порт для http/sse/streamable-http транспортов (по умолчанию: {_DEFAULT_HTTP_PORT}). "
            "Игнорируется для stdio."
        ),
    )
    parser.add_argument(
        "--log-level",
        "-l",
        choices=_VALID_LOG_LEVELS,
        default=None,
        help=(
            "Уровень логирования; перекрывает переменную MCP_FNS_LOG_LEVEL. "
            "По умолчанию INFO."
        ),
    )
    return parser


def _resolve_log_level(cli_value: str | None) -> str:
    """CLI-флаг имеет приоритет над env; фолбэк — INFO.

    Возвращает строку (одну из _VALID_LOG_LEVELS). Никаких silent-fallback
    на невалидные значения — argparse уже валидирует CLI, env-значение
    нормализуется и матчится строго.
    """
    if cli_value is not None:
        return cli_value
    env_raw = os.environ.get("MCP_FNS_LOG_LEVEL")
    if env_raw is None:
        return "INFO"
    env_norm = env_raw.strip().upper()
    if env_norm in _VALID_LOG_LEVELS:
        return env_norm
    raise ValueError(
        f"MCP_FNS_LOG_LEVEL={env_raw!r} — недопустимое значение. "
        f"Допустимые: {', '.join(_VALID_LOG_LEVELS)}."
    )


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI.

    Args:
        argv: список аргументов (без имени программы). Если None — берётся
            из sys.argv[1:]. Возвращает exit-code для программного
            использования (0 — штатное завершение, 2 — ошибка конфигурации).
    """
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    try:
        log_level = _resolve_log_level(args.log_level)
    except ValueError as exc:
        parser.error(str(exc))
        return 2  # pragma: no cover - parser.error вызывает SystemExit(2)

    logging.basicConfig(
        level=log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logger.info(
        "atomno-mcp-fns-check %s starting (transport=%s, cache=%s)",
        __version__,
        args.transport,
        _cache_db_path(),
    )

    run_kwargs: dict[str, Any] = {"transport": args.transport}
    if args.transport in {"http", "sse", "streamable-http"}:
        run_kwargs["host"] = args.host
        run_kwargs["port"] = args.port
    mcp.run(**run_kwargs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
