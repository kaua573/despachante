"""
Serviço de parcelamento e quitação de IPVA.

Regras de negócio:
- tipo_pagamento='avista'    → quitar o registro inteiro de uma vez via quitar_avista()
- tipo_pagamento='parcelado' → somente quitar parcela a parcela via quitar_parcela()
- A troca de modo (avista ↔ parcelado) ao gerar/remover parcelas é controlada aqui.
"""
from __future__ import annotations

import calendar
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Optional

from sqlalchemy.orm import Session

from app.models.ipva import Ipva
from app.models.ipva_parcela import IpvaParcela
from app.models.veiculo import Veiculo
from app.services.base import TenantService


class IpvaService(TenantService):
    # DETRAN-SP: máximo 5 parcelas
    MAX_PARCELAS = 5

    def __init__(self, session: Session, escritorio_id: int) -> None:
        super().__init__(session, escritorio_id)

    # ── Helpers de escopo ────────────────────────────────────────────────────
    # Ipva e IpvaParcela não têm escritorio_id próprio — pertencem a um
    # Veiculo (Ipva) ou a um Ipva (IpvaParcela). Todo acesso por id passa
    # por JOIN até Veiculo pra conferir o escritorio, senão um id
    # sequencial de outro escritório seria acessível só de adivinhar.

    def _ipva_escopado(self, ipva_id: int) -> Optional[Ipva]:
        return (
            self._s.query(Ipva)
            .join(Veiculo, Ipva.veiculo_id == Veiculo.id)
            .filter(Ipva.id == ipva_id, Veiculo.escritorio_id == self.escritorio_id)
            .first()
        )

    def _parcela_escopada(self, parcela_id: int) -> Optional[IpvaParcela]:
        return (
            self._s.query(IpvaParcela)
            .join(Ipva, IpvaParcela.ipva_id == Ipva.id)
            .join(Veiculo, Ipva.veiculo_id == Veiculo.id)
            .filter(IpvaParcela.id == parcela_id, Veiculo.escritorio_id == self.escritorio_id)
            .first()
        )

    # ── Parcelas ──────────────────────────────────────────────────────────────

    def listar_parcelas(self, ipva_id: int) -> list[IpvaParcela]:
        """Retorna parcelas com status de vencimento atualizado antes de retornar."""
        if not self._ipva_escopado(ipva_id):
            return []
        self._atualizar_status_vencidos(ipva_id)
        return (
            self._s.query(IpvaParcela)
            .filter_by(ipva_id=ipva_id)
            .order_by(IpvaParcela.numero)
            .all()
        )

    def gerar_parcelas(
        self,
        ipva_id: int,
        num_parcelas: int,
        valor_total: float,
        data_primeira: str,
    ) -> tuple[bool, str]:
        """
        Gera (ou regenera) as parcelas de um IPVA e marca o registro como 'parcelado'.

        - Remove parcelas existentes antes de criar as novas (regeneração segura).
        - Divide o valor igualmente; centavos de arredondamento vão na última parcela.
        - Vencimentos são mensais a partir de data_primeira.
        - Muda tipo_pagamento para 'parcelado' e limpa pago/data_pagamento do pai.
        """
        if not 1 <= num_parcelas <= self.MAX_PARCELAS:
            return False, f"Número de parcelas deve ser entre 1 e {self.MAX_PARCELAS}."

        ipva = self._ipva_escopado(ipva_id)
        if not ipva:
            return False, "IPVA não encontrado."

        try:
            data_base = date.fromisoformat(data_primeira)
        except (ValueError, TypeError):
            return False, "Data da primeira parcela inválida."

        if valor_total is None or float(valor_total) <= 0:
            return False, "Valor do IPVA deve ser maior que zero para parcelar."

        # Remove parcelas existentes para permitir regeneração
        self._s.query(IpvaParcela).filter_by(ipva_id=ipva_id).delete()

        total = Decimal(str(valor_total))
        valor_parcela = (total / num_parcelas).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        soma_parcelas = valor_parcela * (num_parcelas - 1)
        valor_ultima = total - soma_parcelas  # absorve diferença de centavos

        for i in range(num_parcelas):
            venc = self._avancar_meses(data_base, i)
            valor = valor_ultima if i == num_parcelas - 1 else valor_parcela
            self._s.add(IpvaParcela(
                ipva_id=ipva_id,
                numero=i + 1,
                valor=valor,
                vencimento=venc.isoformat(),
                status="pendente",
            ))

        # Marca o IPVA como parcelado e limpa estado de quitação anterior
        ipva.tipo_pagamento = "parcelado"
        ipva.pago = False
        ipva.data_pagamento = None

        self._s.commit()
        return True, ""

    @staticmethod
    def _validar_data_quitacao(texto) -> tuple[Optional[date], str]:
        """Data de quitação: vazia = hoje; não pode ser futura."""
        bruto = str(texto or "").strip()
        if not bruto:
            return date.today(), ""
        try:
            data = date.fromisoformat(bruto)
        except ValueError:
            return None, "Data de quitação inválida."
        if data > date.today():
            return None, "A data de quitação não pode ser no futuro."
        return data, ""

    def quitar_parcela(self, parcela_id: int, data_quitacao: Optional[str] = None) -> tuple[bool, str]:
        """
        Marca uma parcela como paga e registra a data de quitação (dia em que o
        cliente pagou; se não informada, usa hoje).
        Se todas as parcelas ficarem pagas, sincroniza ipva.pago = True.
        """
        parcela = self._parcela_escopada(parcela_id)
        if not parcela:
            return False, "Parcela não encontrada."
        if parcela.status == "pago":
            return False, "Parcela já está quitada."

        data, erro = self._validar_data_quitacao(data_quitacao)
        if erro:
            return False, erro

        parcela.status = "pago"
        parcela.pago_em = data.isoformat()
        self._s.flush()

        self._sincronizar_status_ipva(parcela.ipva_id)
        self._s.commit()
        return True, ""

    def editar_data_quitacao_parcela(self, parcela_id: int, data_quitacao: str) -> tuple[bool, str, Optional[dict]]:
        """
        Corrige a data de quitação de uma parcela já paga.
        Retorna (ok, mensagem_de_erro, {"de": data_antiga, "para": data_nova}).
        """
        parcela = self._parcela_escopada(parcela_id)
        if not parcela:
            return False, "Parcela não encontrada.", None
        if parcela.status != "pago":
            return False, "Só é possível alterar a data de quitação de uma parcela paga.", None
        if not str(data_quitacao or "").strip():
            return False, "Informe a data de quitação.", None

        data, erro = self._validar_data_quitacao(data_quitacao)
        if erro:
            return False, erro, None

        antiga = parcela.pago_em
        parcela.pago_em = data.isoformat()
        self._s.flush()
        self._sincronizar_status_ipva(parcela.ipva_id)
        self._s.commit()
        return True, "", {"de": antiga, "para": parcela.pago_em}

    def editar_vencimento_parcela(self, parcela_id: int, vencimento: str) -> tuple[bool, str, Optional[dict]]:
        """
        Altera a data de vencimento de uma parcela que ainda não foi paga
        (as datas geradas automaticamente são mensais a partir da 1ª parcela;
        aqui o usuário ajusta uma a uma quando o vencimento real é outro).

        Retorna (ok, mensagem_de_erro, {"de": data_antiga, "para": data_nova}).
        """
        parcela = self._parcela_escopada(parcela_id)
        if not parcela:
            return False, "Parcela não encontrada.", None
        if parcela.status == "pago":
            return False, "Parcela já quitada: o vencimento não pode ser alterado.", None

        try:
            nova = date.fromisoformat(str(vencimento or "").strip())
        except ValueError:
            return False, "Data de vencimento inválida.", None
        if not 2000 <= nova.year <= 2100:
            return False, "Ano do vencimento inválido (use entre 2000 e 2100).", None

        antiga = parcela.vencimento
        parcela.vencimento = nova.isoformat()
        # Mantém o status coerente com a nova data (o status "vencido" só é
        # recalculado automaticamente no sentido pendente -> vencido).
        parcela.status = "vencido" if nova < date.today() else "pendente"
        self._s.commit()
        return True, "", {"de": antiga, "para": parcela.vencimento}

    def editar_valor_parcela(self, parcela_id: int, valor) -> tuple[bool, str, Optional[dict]]:
        """
        Altera o valor de uma parcela (pendente, vencida ou já paga), por
        exemplo para acrescentar juros/multa de atraso ao valor efetivamente
        cobrado. O valor total do IPVA não é alterado.

        Retorna (ok, mensagem_de_erro, {"de": valor_antigo, "para": valor_novo}).
        """
        parcela = self._parcela_escopada(parcela_id)
        if not parcela:
            return False, "Parcela não encontrada.", None

        try:
            texto = str(valor if valor is not None else "").strip().replace(",", ".")
            novo = Decimal(texto).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        except (InvalidOperation, ValueError):
            return False, "Valor inválido.", None
        if novo <= 0:
            return False, "O valor da parcela deve ser maior que zero.", None
        if novo >= Decimal("100000000"):
            return False, "Valor muito alto.", None

        antigo = parcela.valor
        parcela.valor = novo
        self._s.commit()
        return True, "", {
            "de":   float(antigo) if antigo is not None else None,
            "para": float(novo),
        }

    def quitar_avista(self, ipva_id: int) -> tuple[bool, str]:
        """
        Quita o IPVA integralmente (modo à vista).
        Retorna erro 400 se o IPVA estiver configurado como parcelado —
        nesse caso o pagamento deve ser feito parcela a parcela.
        """
        ipva = self._ipva_escopado(ipva_id)
        if not ipva:
            return False, "IPVA não encontrado."

        if ipva.tipo_pagamento == "parcelado":
            return False, (
                "Este IPVA está configurado como parcelado. "
                "Quite cada parcela individualmente."
            )

        if ipva.pago:
            return False, "Este IPVA já está quitado."

        ipva.pago = True
        ipva.data_pagamento = date.today().isoformat()
        self._s.commit()
        return True, ""

    def desfazer_parcelamento(self, ipva_id: int) -> tuple[bool, str]:
        """
        Remove todas as parcelas e volta o IPVA para modo à vista.
        Útil quando o usuário quer trocar o modo de pagamento.
        """
        ipva = self._ipva_escopado(ipva_id)
        if not ipva:
            return False, "IPVA não encontrado."

        self._s.query(IpvaParcela).filter_by(ipva_id=ipva_id).delete()
        ipva.tipo_pagamento = "avista"
        ipva.pago = False
        ipva.data_pagamento = None
        self._s.commit()
        return True, ""

    def status_geral(self, ipva_id: int) -> str:
        """
        Calcula o status derivado das parcelas:
        quitado | parcialmente_pago | vencido | pendente | sem_parcelas
        """
        if not self._ipva_escopado(ipva_id):
            return "sem_parcelas"
        parcelas = (
            self._s.query(IpvaParcela)
            .filter_by(ipva_id=ipva_id)
            .all()
        )
        if not parcelas:
            return "sem_parcelas"

        total   = len(parcelas)
        pagas   = sum(1 for p in parcelas if p.status == "pago")
        vencidas = sum(1 for p in parcelas if p.status == "vencido")

        if pagas == total:
            return "quitado"
        if pagas > 0:
            return "parcialmente_pago"
        if vencidas > 0:
            return "vencido"
        return "pendente"

    # ── Helpers privados ──────────────────────────────────────────────────────

    def _atualizar_status_vencidos(self, ipva_id: int) -> None:
        """Marca como 'vencido' parcelas pendentes cujo vencimento já passou."""
        hoje = date.today().isoformat()
        vencidas = (
            self._s.query(IpvaParcela)
            .filter(
                IpvaParcela.ipva_id == ipva_id,
                IpvaParcela.status == "pendente",
                IpvaParcela.vencimento < hoje,
            )
            .all()
        )
        for p in vencidas:
            p.status = "vencido"
        if vencidas:
            self._s.commit()

    def _sincronizar_status_ipva(self, ipva_id: int) -> None:
        """Atualiza ipva.pago com base no status consolidado das parcelas."""
        ipva = self._ipva_escopado(ipva_id)
        if not ipva:
            return
        status = self.status_geral(ipva_id)
        ipva.pago = (status == "quitado")
        if ipva.pago:
            # Data de quitação do IPVA = a da última parcela paga.
            datas = [
                p.pago_em for p in self._s.query(IpvaParcela).filter_by(ipva_id=ipva_id)
                if p.pago_em
            ]
            ipva.data_pagamento = max(datas) if datas else date.today().isoformat()

    @staticmethod
    def _avancar_meses(data: date, meses: int) -> date:
        """Avança N meses ajustando para o último dia do mês quando necessário."""
        mes_alvo = data.month + meses
        ano_alvo = data.year + (mes_alvo - 1) // 12
        mes_alvo = ((mes_alvo - 1) % 12) + 1
        ultimo_dia = calendar.monthrange(ano_alvo, mes_alvo)[1]
        return date(ano_alvo, mes_alvo, min(data.day, ultimo_dia))
