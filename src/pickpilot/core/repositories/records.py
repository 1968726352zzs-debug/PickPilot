"""追加本轮候选、报价和证据。跨轮复用只能显式引用同一选购内的更早版本。"""

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select

from pickpilot.core.exceptions import RepositoryError
from pickpilot.core.models import EvidenceRecord, PriceSnapshot, Product, ResearchRun
from pickpilot.core.observability.events import append_event
from pickpilot.core.repositories._shared import Repository, document, require_ids, text, timestamp


class _ResearchRecords(Repository):
    async def _product(self, case_id: UUID, run_id: UUID, product_id: UUID) -> Product:
        require_ids(product_id)
        product = await self.session.scalar(
            select(Product).where(
                Product.case_id == case_id, Product.run_id == run_id, Product.id == product_id
            )
        )
        if product is None:
            raise RepositoryError("当前调研中找不到这个候选")
        return product

    async def _previous[T: (Product, EvidenceRecord)](
        self, model: type[T], target: ResearchRun, source_id: UUID
    ) -> T:
        require_ids(source_id)
        # 在查询中一起判断归属、版本先后与对象编号。其他选购即使碰巧有同名商品，
        # 也不能据此提取其明细或私人证据，更不能让新版资料反过来改变旧版。
        source = await self.session.scalar(
            select(model)
            .join(ResearchRun, ResearchRun.id == model.run_id)
            .where(
                model.case_id == target.case_id,
                model.id == source_id,
                ResearchRun.revision < target.revision,
            )
        )
        if source is None:
            raise RepositoryError("本次选购的更早版本中找不到该来源")
        return source


class ProductRepository(_ResearchRecords):
    async def add(
        self, case_id: UUID, run_id: UUID, *, name: str, details: dict[str, Any] | None = None
    ) -> Product:
        await self._writable_run(case_id, run_id)
        row = await self._save(
            Product(
                case_id=case_id,
                run_id=run_id,
                name=text(name),
                details=document(details) if details is not None else {},
            )
        )
        await append_event(
            self.session, run_id, "product.added", "saved", details={"product_id": row.id}
        )
        return row

    async def reuse(self, case_id: UUID, run_id: UUID, *, source_product_id: UUID) -> Product:
        """复用完全相同的规格和店铺。用户改了套餐时改用 add，避免沿用旧证据。"""
        run = await self._writable_run(case_id, run_id)
        source = await self._previous(Product, run, source_product_id)
        row = await self._save(
            Product(
                case_id=case_id,
                run_id=run_id,
                name=source.name,
                details=document(source.details),
                source_product_id=source.id,
            )
        )
        await append_event(
            self.session, run_id, "product.reused", "saved", details={"product_id": row.id}
        )
        return row

    async def list(self, case_id: UUID, run_id: UUID) -> list[Product]:
        require_ids(case_id, run_id)
        query = (
            select(Product)
            .where(Product.case_id == case_id, Product.run_id == run_id)
            .order_by(Product.created_at, Product.id)
        )
        return list(await self.session.scalars(query))


class PriceRepository(_ResearchRecords):
    async def add(
        self,
        case_id: UUID,
        run_id: UUID,
        *,
        product_id: UUID,
        amount: Decimal,
        currency: str,
        source: str,
        checked_at: datetime,
        conditions: dict[str, Any] | None = None,
        valid_until: datetime | None = None,
    ) -> PriceSnapshot:
        # 免费与未知不能混为一谈。拒绝浮点输入，避免把二进制舍入误差固化成历史报价。
        if not isinstance(amount, Decimal) or not amount.is_finite() or amount < 0:
            raise RepositoryError("金额必须为非负、有限的 Decimal")
        await self._writable_run(case_id, run_id)
        await self._product(case_id, run_id, product_id)
        row = await self._save(
            PriceSnapshot(
                case_id=case_id,
                run_id=run_id,
                product_id=product_id,
                amount=amount,
                currency=text(currency),
                source=text(source),
                checked_at=timestamp(checked_at),
                valid_until=timestamp(valid_until) if valid_until is not None else None,
                conditions=document(conditions) if conditions is not None else {},
            )
        )
        await append_event(
            self.session,
            run_id,
            "price.added",
            "saved",
            details={"price_id": row.id, "product_id": row.product_id},
        )
        return row

    async def list(self, case_id: UUID, run_id: UUID) -> list[PriceSnapshot]:
        require_ids(case_id, run_id)
        query = (
            select(PriceSnapshot)
            .where(PriceSnapshot.case_id == case_id, PriceSnapshot.run_id == run_id)
            .order_by(PriceSnapshot.checked_at, PriceSnapshot.created_at, PriceSnapshot.id)
        )
        return list(await self.session.scalars(query))


class EvidenceRepository(_ResearchRecords):
    async def _check_file(
        self, case_id: UUID, file_id: UUID, scope: str | None, *, run_id: UUID | None
    ) -> None:
        from pickpilot.core.storage import require_active_file

        require_ids(file_id)
        if scope is None or not scope.strip():
            raise RepositoryError("关联附件时需要提供授权范围")
        # 持久化的证据只有文件编号。授权范围不写入证据，每次关联或复用时重新核验。
        file = await require_active_file(
            self.session, case_id=case_id, file_id=file_id, scope=scope
        )
        if run_id is not None and file.run_id is not None and file.run_id != run_id:
            raise RepositoryError("附件属于另一轮调研，请通过原证据复用")

    async def add(
        self,
        case_id: UUID,
        run_id: UUID,
        *,
        source: str,
        observed_at: datetime,
        product_id: UUID | None = None,
        price_id: UUID | None = None,
        file_id: UUID | None = None,
        scope: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> EvidenceRecord:
        await self._writable_run(case_id, run_id)
        if product_id is not None:
            await self._product(case_id, run_id, product_id)
        if price_id is not None:
            require_ids(price_id)
            # 同一轮内也可能并列多个候选。结算截图不可挂在另一家店的同款报价上。
            price = await self.session.scalar(
                select(PriceSnapshot.id).where(
                    PriceSnapshot.case_id == case_id,
                    PriceSnapshot.run_id == run_id,
                    PriceSnapshot.product_id == product_id,
                    PriceSnapshot.id == price_id,
                )
            )
            if price is None:
                raise RepositoryError("请关联本轮该候选的报价")
        if file_id is not None:
            await self._check_file(case_id, file_id, scope, run_id=run_id)
        row = await self._save(
            EvidenceRecord(
                case_id=case_id,
                run_id=run_id,
                product_id=product_id,
                price_id=price_id,
                file_id=file_id,
                source=text(source),
                observed_at=timestamp(observed_at),
                details=document(details) if details is not None else {},
            )
        )
        await append_event(
            self.session,
            run_id,
            "evidence.added",
            "saved",
            details={
                "evidence_id": row.id,
                "product_id": row.product_id,
                "evidence_ids": [row.id],
                "price_id": row.price_id,
                "file_id": row.file_id,
            },
        )
        return row

    async def reuse(
        self,
        case_id: UUID,
        run_id: UUID,
        *,
        source_evidence_id: UUID,
        product_id: UUID | None = None,
        scope: str | None = None,
    ) -> EvidenceRecord:
        """引用原证据和原观察时刻，避免把历史材料当成又做了一次查询。"""
        run = await self._writable_run(case_id, run_id)
        source = await self._previous(EvidenceRecord, run, source_evidence_id)
        if source.price_id is not None:
            raise RepositoryError("旧报价的证据仅供历史回看，请重新核价")
        if source.product_id is not None:
            if product_id is None:
                raise RepositoryError("请为商品证据指定本轮对应的候选")
            product = await self._product(case_id, run_id, product_id)
            if product.source_product_id != source.product_id:
                raise RepositoryError("证据与候选的历史来源不一致")
        elif product_id is not None:
            raise RepositoryError("整轮材料不能直接转换为某个候选的证据")
        if source.file_id is not None:
            # 原附件可以来自更早的一轮。上面已核对来源关系，这里再检查当前访问许可。
            await self._check_file(case_id, source.file_id, scope, run_id=None)
        row = await self._save(
            EvidenceRecord(
                case_id=case_id,
                run_id=run_id,
                product_id=product_id,
                file_id=source.file_id,
                source_evidence_id=source.id,
                source=source.source,
                observed_at=source.observed_at,
                details=document(source.details),
            )
        )
        await append_event(
            self.session,
            run_id,
            "evidence.reused",
            "saved",
            details={
                "evidence_id": row.id,
                "product_id": row.product_id,
                "evidence_ids": [row.id],
                "price_id": row.price_id,
                "file_id": row.file_id,
            },
        )
        return row

    async def list(self, case_id: UUID, run_id: UUID) -> list[EvidenceRecord]:
        require_ids(case_id, run_id)
        query = (
            select(EvidenceRecord)
            .where(EvidenceRecord.case_id == case_id, EvidenceRecord.run_id == run_id)
            .order_by(EvidenceRecord.observed_at, EvidenceRecord.created_at, EvidenceRecord.id)
        )
        return list(await self.session.scalars(query))
