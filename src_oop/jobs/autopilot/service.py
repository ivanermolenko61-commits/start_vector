from __future__ import annotations

import asyncio
import logging
import math
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import aiohttp
import pandas as pd
from gspread.utils import rowcol_to_a1

from src_oop.core.my_gspread import GoogleTabs
from src_oop.core.utils_general import load_api_tokens
from src_oop.jobs.autopilot.calculator import AutopilotCalculator
from src_oop.jobs.autopilot.cometa_adv_spend import CometaAdvSpendClient
from src_oop.jobs.autopilot.config import (
    ENABLE_WB_ONLINE_PRICE_PARSING,
    MAX_CONCURRENT_ACCOUNTS,
    UNIT_ARTICLE_COLUMN_NAME,
    UNIT_CLIENT_PRICE_HEADER,
    UNIT_COMPETITOR_PRICE_COMPARISON_HEADER,
    UNIT_EXPECTED_REMAINS_HEADER,
    UNIT_MARGIN_COLUMN_NAME,
    UNIT_REVIEWS_COUNT_HEADER,
    UNIT_WB_DISCOUNT_HEADER,
    autopilot_gs,
    unit_gs,
)
from src_oop.jobs.autopilot.funnel_client import WBFunnelClient
from src_oop.jobs.autopilot.models import AutopilotHourlySummary, MetricValues
from src_oop.jobs.autopilot.monitoring_snapshot import MonitoringSnapshotWriter
from src_oop.jobs.autopilot.product_clients import WBPriceClient, WBPublicCardClient
from src_oop.jobs.autopilot.repository import AutopilotRepository
from src_oop.jobs.autopilot.sheets_writer import (
    AutopilotSheetsWriter,
    MetricWriteResult,
    execute_google_write_pause,
)

logger = logging.getLogger(__name__)


class AutopilotHourlyService:
    def __init__(
        self,
        repository: AutopilotRepository | None = None,
        funnel_client: WBFunnelClient | None = None,
        cometa_client: CometaAdvSpendClient | None = None,
        price_client: WBPriceClient | None = None,
        card_client: WBPublicCardClient | None = None,
    ) -> None:
        """
        Собирает зависимости hourly job автопилота.

        Бизнес-логика:
        позволяет подменять клиенты и repository в тестах, не меняя сценарий
        обновления ПУ: источники данных остаются явными и контролируемыми.
        """
        self.repository = repository or AutopilotRepository()
        self.funnel_client = funnel_client or WBFunnelClient()
        self.cometa_client = cometa_client or CometaAdvSpendClient()
        self.price_client = price_client or WBPriceClient()
        self.card_client = card_client or WBPublicCardClient()
        self.calculator = AutopilotCalculator()

    async def run(self, report_date: date | None = None) -> AutopilotHourlySummary:
        """
        Выполняет полный почасовой цикл обновления ПУ.

        Бизнес-логика:
        сначала доставляет ожидающие срезы мониторинга, читает артикула из ПУ
        и собирает Воронку продаж WB для оперативных
        метрик. Сумма заказов текущего дня заменяется суммой созданных заказов по
        каждому артикулу из `wb_order_feed`, после чего метрики записываются в
        Google Sheets. Сумма заказов записывается первой, и сразу после её
        успешной записи A2 получает время актуализации. После этого сценарий
        дописывает расходы Cometa, рекламную активность, прибыль по ИУ по
        формуле daily-витрины с резервом из «Мар» UNIT, остатки и отзывы и остальные нужные
        показатели порциями; сравнение с конкурентами берётся из UNIT в F,
        CPM и «Органика» не выгружаются. Онлайн-парсинг
        цен/СПП/рейтинга WB временно защищен
        флагом. Первый успешный финансовый срез часа сохраняется в БД до
        дополнительных блоков и независимо от результата записи ПУ. День
        определяется по Москве, пересечение полуночи запрещает смешанный срез.
        """
        summary = AutopilotHourlySummary()
        self._publish_monitoring(summary)
        collection_started = datetime.now(ZoneInfo("Europe/Moscow"))
        report_date = report_date or collection_started.date()

        autopilot_connector = GoogleTabs(
            table_title=autopilot_gs["title"],
            sheet_title=autopilot_gs["hourly_sheet"],
        )
        writer = AutopilotSheetsWriter(autopilot_connector)
        articles = writer.read_articles()
        summary.articles_total = len(articles)

        article_accounts: dict[int, str] = {}
        tokens_by_account: dict[str, str] = {}
        try:
            article_accounts = self.repository.fetch_article_accounts(articles)
            tokens_by_account = load_api_tokens()
            funnel_df = await self._collect_funnel_data(
                report_date=report_date,
                articles=articles,
                article_accounts=article_accounts,
                tokens_by_account=tokens_by_account,
            )
        except Exception as error:
            logger.warning(
                "Воронка WB недоступна; продолжаем расчёт по заказам БД: error_type=%s",
                type(error).__name__,
            )
            funnel_df = pd.DataFrame()
        summary.funnel_rows = len(funnel_df.index)
        funnel_metrics = self.calculator.dataframe_to_metric_dicts(funnel_df)
        try:
            today_orders_metrics = self.repository.fetch_today_orders_metrics(
                report_date=report_date,
                articles=articles,
            )
        except Exception as error:
            summary.monitoring_capture_status = "incomplete"
            summary.finished_at = datetime.now()
            logger.error(
                "Исходные данные заказов не получены; новый срез и обновление ПУ прерваны: "
                "error_type=%s", type(error).__name__,
            )
            return summary
        orders_sum_values = today_orders_metrics["orders_sum_rub"]
        # Сумма и количество должны относиться к одному набору заказов из
        # wb_order_feed; иначе средняя цена и прибыль по ИУ рассчитываются
        # на несовместимых числителе и знаменателе.
        funnel_metrics["orders_count"] = today_orders_metrics["orders_count"]
        funnel_metrics["orders_sum_rub"] = orders_sum_values
        order_prices = today_orders_metrics["orders_avg_price"]
        expected_articles_count = len(set(articles))
        orders_sum_write_results = self._write_metrics(
            writer=writer,
            metrics={"orders_sum_rub": orders_sum_values},
            articles=articles,
            summary=summary,
        )
        orders_sum_result = orders_sum_write_results.get("orders_sum_rub")
        if (
            articles
            and orders_sum_result is not None
            and orders_sum_result.written
            and orders_sum_result.rows == len(articles)
        ):
            writer.update_status(datetime.now())
        else:
            logger.warning(
                "Статус A2 не обновлён: диапазон суммы заказов не записан полностью | "
                "articles=%s | expected_articles=%s | funnel_values=%s | written=%s | written_rows=%s",
                len(articles),
                expected_articles_count,
                len(orders_sum_values),
                orders_sum_result.written if orders_sum_result else False,
                orders_sum_result.rows if orders_sum_result else 0,
            )

        funnel_metrics_without_orders_sum = {
            metric_name: values_by_article
            for metric_name, values_by_article in funnel_metrics.items()
            if metric_name != "orders_sum_rub"
        }
        self._write_metrics(
            writer=writer,
            metrics=funnel_metrics_without_orders_sum,
            articles=articles,
            summary=summary,
        )

        unit_remains: MetricValues = {}
        unit_wb_discount: MetricValues = {}
        unit_client_prices: MetricValues = {}
        unit_reviews_count: MetricValues = {}
        unit_margins: MetricValues = {}
        unit_competitor_price_comparison: MetricValues = {}
        try:
            unit_connector = GoogleTabs(
                table_title=unit_gs["title"], sheet_title=unit_gs["unit_sheet"],
            )
            (
                unit_remains,
                unit_wb_discount,
                unit_client_prices,
                unit_reviews_count,
                unit_margins,
                unit_competitor_price_comparison,
            ) = self._load_unit_metrics(unit_connector)
        except Exception as error:
            logger.warning(
                "Данные UNIT не получены после повторов; остаток, скидка, цена, отзывы "
                "резервная маржа и сравнение цен с конкурентами пропущены, "
                "сценарий продолжается: error_type=%s",
                type(error).__name__,
            )

        adv_spend: MetricValues = {}
        calculation_metrics: dict[str, MetricValues] = {}
        try:
            adv_spend = await self.cometa_client.fetch_today_spend(articles=articles)
            summary.cometa_rows = len(adv_spend)
            db_calculation_failed = False
            try:
                profit_inputs = self.repository.fetch_profit_calculation_inputs(
                    report_date=report_date, articles=articles,
                )
            except Exception as error:
                profit_inputs = {}
                db_calculation_failed = True
                logger.warning(
                    "Не удалось получить справочники БД для прибыли по ИУ; "
                    "будет использована маржа UNIT: error_type=%s",
                    type(error).__name__,
                )
            try:
                calculation_metrics = self.calculator.calculate_financial_metrics(
                    funnel_metrics=funnel_metrics,
                    adv_spend=adv_spend,
                    profit_inputs=profit_inputs,
                )
            except Exception as error:
                calculation_metrics = {}
                db_calculation_failed = True
                logger.warning(
                    "Расчет прибыли по ИУ завершился ошибкой; будет использована маржа UNIT, "
                    "остальные финансовые метрики пропущены: error_type=%s",
                    type(error).__name__,
                )
            self._apply_unit_margin_fallback(
                calculation_metrics,
                unit_margins,
                adv_spend,
                db_calculation_failed,
            )
            summary.monitoring_capture_status = self._write_monitoring_snapshot(
                orders_sum=orders_sum_values,
                orders_count=today_orders_metrics["orders_count"],
                adv_spend=adv_spend,
                profit_by_cond_orders=calculation_metrics.get("profit_by_cond_orders", {}),
                collection_started=collection_started,
                report_date=report_date,
                articles=articles,
            )
        except Exception as error:
            summary.monitoring_capture_status = "incomplete"
            logger.warning(
                "Исходные данные финансового среза не получены; мониторинг пропущен, "
                "остальные метрики продолжаются: error_type=%s", type(error).__name__,
            )
        self._publish_monitoring(summary)

        advert_metrics: dict[str, MetricValues] = {}
        try:
            activity_by_article = self.repository.fetch_today_advert_activity(report_date)
            advert_metrics = self.calculator.calculate_advert_metrics(
                activity_by_article=activity_by_article, adv_spend=adv_spend,
            )
            advert_metrics.pop("cpm", None)
        except Exception as error:
            logger.warning(
                "Рекламная статистика недоступна, остальные метрики продолжаются: error_type=%s",
                type(error).__name__,
            )

        payment_types: MetricValues = {}
        try:
            payment_types = await self.cometa_client.fetch_payment_types(articles=articles)
        except Exception as error:
            logger.warning(
                "Типы рекламной модели Cometa недоступны; поле AS пропущено, "
                "остальные метрики продолжаются: error_type=%s",
                type(error).__name__,
            )

        remaining_metrics: dict[str, MetricValues] = {}
        remaining_metrics["adv_spend"] = adv_spend
        remaining_metrics["unit_free_stock"] = unit_remains
        remaining_metrics["spp"] = unit_wb_discount
        remaining_metrics["payment_type"] = payment_types
        remaining_metrics["reviews_count"] = unit_reviews_count
        remaining_metrics["competitor_price_comparison"] = unit_competitor_price_comparison
        logger.info("Свободные остатки UNIT подготовлены для почасовой записи в ПУ: rows=%s", len(unit_remains))
        logger.info("Фактическая скидка WB из UNIT подготовлена для почасовой записи в ПУ: rows=%s", len(unit_wb_discount))
        logger.info("Типы оплаты рекламы подготовлены для записи в AS: rows=%s", len(payment_types))
        logger.info("Количество отзывов WB из UNIT подготовлено для записи в H: rows=%s", len(unit_reviews_count))
        logger.info(
            "Сравнение цен с конкурентами из UNIT подготовлено для записи в F: rows=%s",
            len(unit_competitor_price_comparison),
        )
        remaining_metrics.update(calculation_metrics)
        remaining_metrics.update(advert_metrics)

        # Цена UNIT приоритетна; далее средняя цена заказов и API цен WB.
        order_prices = self._prefer_positive_prices(unit_client_prices, order_prices)
        fallback_articles = {
            article_id
            for article_id in articles
            if article_id not in order_prices
            or not self._is_positive_price(order_prices[article_id])
        }
        if fallback_articles:
            try:
                fallback_prices = await self._collect_full_prices(
                    articles=sorted(fallback_articles),
                    article_accounts=article_accounts,
                    tokens_by_account=tokens_by_account,
                )
            except Exception as error:
                fallback_prices = {}
                logger.warning(
                    "Дополнительные цены WB недоступны; продолжаем запись метрик: error_type=%s",
                    type(error).__name__,
                )
            order_prices = self._prefer_positive_prices(order_prices, fallback_prices)
            logger.info(
                "Для артикула без заказов использована резервная цена WB API: rows=%s",
                len(fallback_prices),
            )
        if order_prices:
            remaining_metrics["full_price"] = order_prices

        if ENABLE_WB_ONLINE_PRICE_PARSING:
            try:
                full_prices = await self._collect_full_prices(
                    articles=articles,
                    article_accounts=article_accounts,
                    tokens_by_account=tokens_by_account,
                )
                card_snapshots = await self.card_client.fetch_cards(
                    articles=articles,
                    full_prices=full_prices,
                )
                summary.wb_card_rows = len(card_snapshots)
                summary.spp_history_rows = self.repository.insert_spp_history_changes(card_snapshots)
                card_metrics = self.calculator.card_snapshots_to_metrics(card_snapshots)
                card_metrics.pop("spp", None)
                # Цена из заказов имеет приоритет над независимым снэпшотом WB API.
                card_metrics.pop("full_price", None)
                remaining_metrics.update(card_metrics)
                remaining_metrics["spp"] = unit_wb_discount
            except Exception as error:
                logger.warning(
                    "Онлайн-карточки WB недоступны; продолжаем запись метрик: error_type=%s",
                    type(error).__name__,
                )
        else:
            logger.info("Онлайн-парсинг цен и карточек WB отключен для почасового сценария ПУ.")

        remaining_write_results = self._write_metrics(
            writer=writer,
            metrics=remaining_metrics,
            articles=articles,
            summary=summary,
        )
        monitoring_results = {
            "orders_sum_rub": orders_sum_write_results.get("orders_sum_rub"),
            "adv_spend": remaining_write_results.get("adv_spend"),
            "profit_by_cond_orders": remaining_write_results.get(
                "profit_by_cond_orders"
            ),
        }
        summary.monitoring_pu_written = all(
            self._is_complete_metric_write(result, len(articles))
            for result in monitoring_results.values()
        )
        logger.info(
            "Итог мониторинга hourly: capture=%s synced=%s conflicts=%s "
            "delivery_failed=%s delivery_locked=%s pu_written=%s",
            summary.monitoring_capture_status, summary.monitoring_synced,
            summary.monitoring_conflicts, summary.monitoring_delivery_failed,
            summary.monitoring_delivery_locked, summary.monitoring_pu_written,
        )
        summary.finished_at = datetime.now()
        return summary

    @staticmethod
    def _is_complete_metric_write(
        result: MetricWriteResult | None,
        expected_rows: int,
    ) -> bool:
        """Проверяет, что метрика полностью записана в текущий блок ПУ."""
        return (
            result is not None
            and result.written
            and result.rows == expected_rows
        )

    @staticmethod
    def _write_monitoring_snapshot(
        orders_sum: MetricValues,
        orders_count: MetricValues,
        adv_spend: MetricValues,
        profit_by_cond_orders: MetricValues,
        collection_started: datetime,
        report_date: date,
        articles: list[int],
    ) -> str:
        """Сохраняет полный финансовый срез в архив без зависимости от записи ПУ.

        Расчёт прибыли покрывает все полученные заказы. Пустой успешный ответ
        источника допустим, пустой список артикулов ПУ нет. Исторический запуск
        и сбор через полночь не создают смешанный срез. Ошибка архива не отменяет ПУ.
        """
        captured_at = datetime.now(ZoneInfo("Europe/Moscow"))
        if report_date != captured_at.date() or collection_started.date() != captured_at.date():
            logger.warning("Мониторинг пропущен: историческая дата или сбор через полночь; ПУ продолжается.")
            return "skipped_date"
        if captured_at.hour == 0:
            logger.info("Мониторинг: час 00:00 пропущен; первый час суток начинается с 01:00.")
            return "skipped_hour"
        valid = (
            bool(articles)
            and set(orders_count) == set(orders_sum) == set(profit_by_cond_orders)
            and set(orders_count).issubset(articles)
            and set(adv_spend).issubset(articles)
        )
        if not valid:
            logger.warning("Исходные данные среза неполны; мониторинг пропущен, ПУ продолжается.")
            return "incomplete"
        try:
            count = AutopilotHourlyService._sum_metric(orders_count)
            if any(float(value) < 0 or not float(value).is_integer() for value in orders_count.values()):
                raise ValueError("Некорректное количество заказов в срезе.")
            saved = MonitoringSnapshotWriter().upsert_snapshot(
                orders_sum=AutopilotHourlyService._sum_metric(orders_sum),
                orders_count=int(count),
                adv_spend=AutopilotHourlyService._sum_metric(adv_spend),
                profit_by_cond_orders=AutopilotHourlyService._sum_metric(
                    profit_by_cond_orders,
                ),
                snapshot_at=captured_at,
            )
            return "saved" if saved else "existing"
        except (ValueError, TypeError, ArithmeticError):
            logger.warning("Числа среза некорректны; мониторинг пропущен, ПУ продолжается.")
            return "incomplete"
        except Exception as error:
            logger.error(
                "Не удалось сохранить срез в БД; ПУ продолжает работу: error_type=%s",
                type(error).__name__,
            )
            return "failed"

    @staticmethod
    def _publish_monitoring(summary: AutopilotHourlySummary) -> None:
        """Доставляет архив до сбора и после сохранения, не блокируя ПУ при ошибке."""
        try:
            result = MonitoringSnapshotWriter().publish_pending()
            summary.monitoring_synced += result.synced
            summary.monitoring_conflicts = result.conflicts
            summary.monitoring_delivery_failed = result.failed
            summary.monitoring_delivery_locked = result.locked
        except Exception as error:
            summary.monitoring_delivery_failed = True
            logger.warning(
                "Доставка мониторинга недоступна; архив ожидает публикации, ПУ продолжается: "
                "error_type=%s", type(error).__name__,
            )

    @staticmethod
    def _sum_metric(values_by_article: MetricValues) -> float:
        """Суммирует итог без пропуска повреждённых чисел, защищая полный срез часа."""
        total = Decimal(0)
        for value in values_by_article.values():
            number = Decimal(str(value))
            if not number.is_finite():
                raise ValueError("Метрика мониторинга содержит некорректное число.")
            total += number
        return float(total)

    async def _collect_funnel_data(
        self,
        report_date: date,
        articles: list[int],
        article_accounts: dict[int, str],
        tokens_by_account: dict[str, str],
    ) -> pd.DataFrame:
        """
        Собирает воронку WB по всем кабинетам, к которым относятся артикула ПУ.

        Бизнес-логика:
        группирует артикула по кабинету, чтобы каждый WB token запрашивал только свои товары.
        Неуспешный кабинет не блокирует расчет остальных кабинетов.
        """
        articles_by_account = self._group_articles_by_account(articles, article_accounts)
        semaphore = asyncio.Semaphore(MAX_CONCURRENT_ACCOUNTS)
        async with aiohttp.ClientSession() as session:
            tasks = [
                self._fetch_account_funnel_safe(
                    semaphore=semaphore,
                    session=session,
                    account=account,
                    token=token,
                    nm_ids=articles_by_account.get(account.casefold(), []),
                    report_date=report_date,
                )
                for account, token in tokens_by_account.items()
                if articles_by_account.get(account.casefold())
            ]
            frames = await asyncio.gather(*tasks)

        clean_frames = [frame for frame in frames if not frame.empty]
        if not clean_frames:
            return pd.DataFrame()
        return pd.concat(clean_frames, ignore_index=True)

    async def _fetch_account_funnel_safe(
        self,
        semaphore: asyncio.Semaphore,
        session: aiohttp.ClientSession,
        account: str,
        token: str,
        nm_ids: list[int],
        report_date: date,
    ) -> pd.DataFrame:
        """
        Безопасно получает воронку одного кабинета WB.

        Бизнес-логика:
        если один кабинет WB вернул ошибку, job логирует проблему и продолжает обновление
        по остальным кабинетам, оставляя пропуски для недоступных данных.
        """
        async with semaphore:
            try:
                return await self.funnel_client.fetch_account_funnel(
                    session=session,
                    account=account,
                    token=token,
                    nm_ids=nm_ids,
                    report_date=report_date,
            )
            except Exception:
                logger.exception(
                    "Не удалось загрузить Воронку WB по кабинету, сценарий продолжает остальные кабинеты: "
                    "account=%s",
                    account,
                )
                return pd.DataFrame()

    async def _collect_full_prices(
        self,
        articles: list[int],
        article_accounts: dict[int, str],
        tokens_by_account: dict[str, str],
    ) -> dict[int, float]:
        """
        Собирает полные цены WB по всем кабинетам, когда онлайн-парсинг явно включен.

        Бизнес-логика:
        полные цены нужны для колонок цены и расчета СПП. Сейчас вызов этой функции защищен
        флагом ENABLE_WB_ONLINE_PRICE_PARSING, чтобы временно не дергать нестабильный публичный
        контур WB и не мешать записи остальных метрик ПУ.
        """
        articles_by_account = self._group_articles_by_account(articles, article_accounts)
        async with aiohttp.ClientSession() as session:
            tasks = [
                self.price_client.fetch_full_prices_by_account(
                    session=session,
                    account=account,
                    token=token,
                    articles=set(articles_by_account.get(account.casefold(), [])),
                )
                for account, token in tokens_by_account.items()
                if articles_by_account.get(account.casefold())
            ]
            results = await asyncio.gather(*tasks, return_exceptions=True)

        prices: dict[int, float] = {}
        for result in results:
            if isinstance(result, Exception):
                logger.warning("Кабинет WB с ценами пропущен после ошибки, сценарий продолжается: %s", result)
                continue
            prices.update(result)
        return prices

    @staticmethod
    def _group_articles_by_account(
        articles: list[int],
        article_accounts: dict[int, str],
    ) -> dict[str, list[int]]:
        """
        Группирует артикула ПУ по личным кабинетам WB.

        Бизнес-логика:
        обеспечивает корректное использование WB tokens: каждый запрос содержит только
        товары своего кабинета. Сравнение аккаунтов выполняется без учета регистра.
        """
        result: dict[str, list[int]] = defaultdict(list)
        normalized_articles = {
            article_id: account.casefold()
            for article_id, account in article_accounts.items()
        }
        for article_id in articles:
            account = normalized_articles.get(article_id)
            if account:
                result[account].append(article_id)
        return dict(result)

    @staticmethod
    def _load_unit_metrics(
        connector: GoogleTabs,
    ) -> tuple[MetricValues, MetricValues, MetricValues, MetricValues, MetricValues, MetricValues]:
        """Читает остатки, скидку, цену, отзывы, маржу и сравнение цен UNIT.

        Заголовки определяют смещаемые колонки. Общая колонка артикулов читается
        вместе с метриками. Пустые значения пропускаются, скидка переводится
        в долю. Клиентская цена служит резервом для текущего дня, когда WB
        источники не дали положительную цену. Количество отзывов передается в
        фиксированную колонку H, а «Мар» резервирует нулевой или ошибочный расчет
        прибыли по ИУ. Сравнение с конкурентами переносится в F: проценты
        становятся долей для формата Sheets, текстовые статусы сохраняются.
        Отсутствие заголовка не блокирует остальные метрики.
        """
        worksheet = connector.sheet_title
        headers = connector.execute_with_retry(
            "чтение заголовков UNIT", worksheet.row_values, 1,
        )
        names = (
            UNIT_ARTICLE_COLUMN_NAME,
            UNIT_EXPECTED_REMAINS_HEADER,
            UNIT_WB_DISCOUNT_HEADER,
            UNIT_CLIENT_PRICE_HEADER,
            UNIT_REVIEWS_COUNT_HEADER,
            UNIT_MARGIN_COLUMN_NAME,
            UNIT_COMPETITOR_PRICE_COMPARISON_HEADER,
        )
        indexes = {
            name: AutopilotHourlyService._find_unit_column_index(headers, name)
            for name in names
        }
        if indexes[UNIT_ARTICLE_COLUMN_NAME] is None:
            logger.warning("В UNIT отсутствует колонка артикулов; остаток и скидка пропущены.")
            return {}, {}, {}, {}, {}, {}
        available = [name for name in names if indexes[name] is not None]
        for name in names:
            if indexes[name] is None:
                logger.warning("В UNIT отсутствует колонка; остальные метрики продолжаются: column=%s", name)
        ranges = [
            f"{rowcol_to_a1(2, indexes[name])}:{rowcol_to_a1(worksheet.row_count, indexes[name])}"
            for name in available
        ]
        raw = connector.execute_with_retry(
            "чтение артикулов, остатка и скидки UNIT",
            worksheet.batch_get, ranges, value_render_option="FORMATTED_VALUE",
        )
        columns = {
            name: [row[0] if row else "" for row in values]
            for name, values in zip(available, raw, strict=True)
        }
        remains: MetricValues = {}
        discounts: MetricValues = {}
        client_prices: MetricValues = {}
        reviews_count: MetricValues = {}
        margins: MetricValues = {}
        competitor_price_comparison: MetricValues = {}
        for position, sku in enumerate(columns[UNIT_ARTICLE_COLUMN_NAME]):
            sku_text = str(sku).strip()
            if not sku_text.isdigit():
                continue
            for name, output in (
                (UNIT_EXPECTED_REMAINS_HEADER, remains),
                (UNIT_WB_DISCOUNT_HEADER, discounts),
                (UNIT_CLIENT_PRICE_HEADER, client_prices),
                (UNIT_REVIEWS_COUNT_HEADER, reviews_count),
                (UNIT_MARGIN_COLUMN_NAME, margins),
                (UNIT_COMPETITOR_PRICE_COMPARISON_HEADER, competitor_price_comparison),
            ):
                column = columns.get(name, [])
                if position >= len(column):
                    continue
                if name == UNIT_COMPETITOR_PRICE_COMPARISON_HEADER:
                    raw_value = str(column[position]).strip()
                    if not raw_value:
                        continue
                    numeric_value = (
                        raw_value.replace("%", "").replace("\xa0", "")
                        .replace(" ", "").replace(",", ".")
                    )
                    try:
                        number = Decimal(numeric_value)
                        if number.is_finite():
                            output[int(sku_text)] = (
                                float(number / 100)
                                if "%" in raw_value else float(number)
                            )
                    except InvalidOperation:
                        output[int(sku_text)] = raw_value
                    continue
                value = (
                    str(column[position]).strip().replace("%", "")
                    .replace("\xa0", "").replace(" ", "").replace(",", ".")
                )
                if not value:
                    continue
                try:
                    number = Decimal(value)
                    if not number.is_finite():
                        continue
                    output[int(sku_text)] = (
                        int(number)
                        if name == UNIT_EXPECTED_REMAINS_HEADER
                        else float(number / 100)
                        if name == UNIT_WB_DISCOUNT_HEADER
                        else int(number)
                        if name == UNIT_REVIEWS_COUNT_HEADER
                        else float(number / 100)
                        if name == UNIT_MARGIN_COLUMN_NAME
                        else float(number)
                    )
                except (ValueError, ArithmeticError):
                    continue
        return (
            remains, discounts, client_prices, reviews_count, margins,
            competitor_price_comparison,
        )

    @staticmethod
    def _apply_unit_margin_fallback(
        calculation_metrics: dict[str, MetricValues],
        unit_margins: MetricValues,
        adv_spend: MetricValues,
        db_calculation_failed: bool,
    ) -> int:
        """Подменяет нулевую или недоступную прибыль по ИУ значением из UNIT.

        Бизнес-правило hourly: если расчет в БД завершился ошибкой либо дал
        нулевую прибыль для артикула, используем его значение «Мар» без
        дополнительного умножения; затем пересчитываем чистую прибыль за вычетом
        расходов Cometa. Артикулы без значения «Мар» остаются без подстановки.
        """
        profits = calculation_metrics.setdefault("profit_by_cond_orders", {})
        net_profits = calculation_metrics.setdefault("net_profit_after_ad", {})
        changed = 0
        for article_id, margin_value in unit_margins.items():
            try:
                fallback = float(margin_value)
                if not math.isfinite(fallback):
                    continue
            except (TypeError, ValueError, ArithmeticError):
                continue
            if not db_calculation_failed and profits.get(article_id) != 0:
                continue
            profits[article_id] = fallback
            net_profits[article_id] = fallback - float(adv_spend.get(article_id, 0) or 0)
            changed += 1
        if changed:
            logger.warning(
                "Для прибыли по ИУ применена маржа из UNIT: articles=%s db_error=%s",
                changed,
                db_calculation_failed,
            )
        return changed

    @staticmethod
    def _prefer_positive_prices(
        primary_prices: MetricValues,
        secondary_prices: MetricValues,
    ) -> MetricValues:
        """Объединяет цены, сохраняя приоритет первого положительного источника.

        Бизнес-правило текущего дня: положительная цена из UNIT имеет приоритет,
        затем используется средняя цена созданных заказов из `wb_order_feed`,
        затем резервная цена WB API. Пустые, нулевые и некорректные значения
        первого источника не блокируют следующий источник; история не меняется.
        """
        result: MetricValues = {}
        for article_id in set(primary_prices) | set(secondary_prices):
            primary = primary_prices.get(article_id)
            secondary = secondary_prices.get(article_id)
            if AutopilotHourlyService._is_positive_price(primary):
                result[article_id] = float(primary)
            elif AutopilotHourlyService._is_positive_price(secondary):
                result[article_id] = float(secondary)
        return result

    @staticmethod
    def _is_positive_price(value: object) -> bool:
        """Проверяет положительность цены, чтобы ноль разрешал переход к резерву."""
        try:
            return value is not None and float(value) > 0
        except (TypeError, ValueError, ArithmeticError):
            return False

    @staticmethod
    def _find_unit_column_index(headers: list[str], expected_header: str) -> int | None:
        """
        Ищет 1-based индекс колонки UNIT по названию заголовка.

        Бизнес-логика:
        UNIT часто меняет порядок колонок, поэтому сценарий должен опираться на
        смысловое название поля, а не на фиксированную букву. Нормализация
        пробелов и переносов строк защищает запись свободного остатка от
        небольших визуальных изменений шапки таблицы.
        """
        normalized_expected = AutopilotHourlyService._normalize_unit_header(expected_header)
        for index, header in enumerate(headers, start=1):
            if AutopilotHourlyService._normalize_unit_header(header) == normalized_expected:
                return index
        return None

    @staticmethod
    def _normalize_unit_header(value: object) -> str:
        """
        Нормализует заголовок UNIT для надежного сравнения.

        Бизнес-логика:
        переносы строк, двойные пробелы и неразрывные пробелы в Google Sheets
        не должны ломать поиск колонок `Артикул` и `Свободный остаток
        (сервис)`, если само название поля осталось тем же.
        """
        return " ".join(str(value).replace("\xa0", " ").split()).casefold()

    @staticmethod
    def _load_unit_margins(connector: GoogleTabs) -> dict[int, float]:
        """
        Читает маржу по артикулам из UNIT.

        Бизнес-логика:
        маржа участвует в расчете прибыли с заказов по ИУ. Если маржа не найдена,
        расчет использует legacy fallback `1.0`, как в старом скрипте.
        """
        values = connector.sheet_title.get_all_values()
        if not values:
            return {}

        headers = values[0]
        if UNIT_MARGIN_COLUMN_NAME not in headers:
            logger.warning("В UNIT не найдена колонка маржи, расчет использует fallback: column=%s", UNIT_MARGIN_COLUMN_NAME)
            return {}

        margin_index = headers.index(UNIT_MARGIN_COLUMN_NAME)
        result: dict[int, float] = {}
        for row in values[1:]:
            if not row:
                continue
            article_text = str(row[0]).strip()
            if not article_text.isdigit() or margin_index >= len(row):
                continue
            margin_text = str(row[margin_index]).strip().replace("%", "").replace(",", ".")
            if margin_text == "":
                continue
            try:
                result[int(article_text)] = float(margin_text) / 100
            except ValueError:
                continue
        return result

    @staticmethod
    def _write_metrics(
        writer: AutopilotSheetsWriter,
        metrics: dict[str, MetricValues],
        articles: list[int],
        summary: AutopilotHourlySummary,
    ) -> dict[str, MetricWriteResult]:
        """
        Последовательно записывает все подготовленные метрики в ПУ.

        Бизнес-логика:
        одна метрика равна одной порции записи. Ошибка конкретной метрики фиксируется
        в summary, но не останавливает запись следующих метрик. Результаты
        возвращаются вызывающему сценарию, чтобы A2 подтверждал только успешную
        запись суммы заказов.
        """
        results_by_metric: dict[str, MetricWriteResult] = {}
        for metric_name, values_by_article in metrics.items():
            summary.metrics_attempted += 1
            result = writer.write_metric(
                metric_name=metric_name,
                values_by_article=values_by_article,
                articles=articles,
            )
            if result.written:
                summary.metrics_written += 1
            else:
                summary.metrics_failed.append(metric_name)
            results_by_metric[metric_name] = result
            execute_google_write_pause()
        return results_by_metric
