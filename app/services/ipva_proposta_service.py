"""
Proposta de IPVA por veículo/ano: monta as opções que o escritório envia ao
cliente (à vista com desconto, à vista sem desconto e parcelado), guarda a
escolha do cliente e, ao confirmar, cria o IPVA real a partir dela.

Regras de segurança dos dados:
- a proposta fica em tabela própria (`ipva_proposta`); só ao confirmar a
  escolha é criado um registro em `ipva`/`ipva_parcela`;
- nunca sobrescreve nem apaga um IPVA já existente: se o veículo já tem IPVA
  lançado no ano, a escolha é recusada;
- desfazer a escolha só apaga o IPVA criado pela própria proposta, e só se
  nada nele foi pago.
"""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Optional

from sqlalchemy.orm import Session

from app.models.ipva import Ipva
from app.models.ipva_parcela import IpvaParcela
from app.models.ipva_proposta import IpvaProposta
from app.models.veiculo import Veiculo
from app.services.base import TenantService

ROTULO_OPCAO = {
    "avista_desconto": "À vista com desconto",
    "avista": "À vista sem desconto",
    "parcelado": "Parcelado",
}


def _data(texto, rotulo: str) -> tuple[Optional[str], str]:
    bruto = str(texto or "").strip()
    if not bruto:
        return None, ""
    try:
        return date.fromisoformat(bruto).isoformat(), ""
    except ValueError:
        return None, f"{rotulo}: data inválida."


def _valor(texto, rotulo: str) -> tuple[Optional[Decimal], str]:
    bruto = str(texto if texto is not None else "").strip().replace(",", ".")
    if not bruto:
        return None, ""
    try:
        v = Decimal(bruto).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None, f"{rotulo}: valor inválido."
    if v < 0:
        return None, f"{rotulo}: o valor não pode ser negativo."
    return v, ""


class IpvaPropostaService(TenantService):
    def __init__(self, session: Session, escritorio_id: int) -> None:
        super().__init__(session, escritorio_id)

    # ── Escopo ───────────────────────────────────────────────────────────────

    def _veiculo(self, veiculo_id: int) -> Optional[Veiculo]:
        return self.scoped(Veiculo).filter_by(id=veiculo_id).first()

    def _proposta(self, proposta_id: int) -> Optional[IpvaProposta]:
        return (
            self._s.query(IpvaProposta)
            .join(Veiculo, IpvaProposta.veiculo_id == Veiculo.id)
            .filter(IpvaProposta.id == proposta_id, Veiculo.escritorio_id == self.escritorio_id)
            .first()
        )

    def _ipva_do_ano(self, veiculo_id: int, ano: int) -> Optional[Ipva]:
        return (
            self._s.query(Ipva)
            .filter(Ipva.veiculo_id == veiculo_id, Ipva.ano_referencia == ano)
            .order_by(Ipva.id).first()
        )

    @staticmethod
    def _tem_pagamento(ipva: Ipva) -> bool:
        return bool(ipva.pago) or any(p.status == "pago" for p in ipva.parcelas)

    def _sincronizar_escolha(self, p: IpvaProposta) -> None:
        """Se o IPVA criado pela escolha foi excluído em outra tela, volta para 'sem escolha'."""
        if p.opcao_escolhida and not (p.ipva_id and self._s.get(Ipva, p.ipva_id)):
            p.opcao_escolhida = None
            p.ipva_id = None
            self._s.commit()

    # ── Consulta ─────────────────────────────────────────────────────────────

    def listar_cliente(self, cliente_id: int, ano: int) -> list[dict]:
        veiculos = (
            self.scoped(Veiculo).filter_by(cliente_id=cliente_id).order_by(Veiculo.placa).all()
        )
        ids = [v.id for v in veiculos]
        propostas = {}
        if ids:
            for p in (self._s.query(IpvaProposta)
                      .filter(IpvaProposta.veiculo_id.in_(ids), IpvaProposta.ano_referencia == ano).all()):
                self._sincronizar_escolha(p)
                propostas[p.veiculo_id] = p
        itens = []
        for v in veiculos:
            ipva = self._ipva_do_ano(v.id, ano)
            p = propostas.get(v.id)
            itens.append({
                **v.to_dict(),
                "proposta": p.to_dict() if p else None,
                # IPVA já lançado no ano (que não veio desta proposta) bloqueia a escolha.
                "ipva_existente": bool(ipva and not (p and p.ipva_id == ipva.id)),
            })
        return itens

    def pendentes_para_pdf(self, cliente_id: int, ano: int) -> list[dict]:
        """Veículos com proposta ainda sem escolha, para o documento enviado ao cliente."""
        return [i for i in self.listar_cliente(cliente_id, ano)
                if i["proposta"] and not i["proposta"]["opcao_escolhida"]]

    # ── Edição ───────────────────────────────────────────────────────────────

    def salvar(self, veiculo_id: int, ano: int, dados: dict) -> tuple[Optional[IpvaProposta], str]:
        if not self._veiculo(veiculo_id):
            return None, "Veículo não encontrado."
        if not (2000 <= ano <= 2100):
            return None, "Ano inválido."

        vd, e1 = _valor(dados.get("valor_desconto"), "Valor à vista com desconto")
        vs, e2 = _valor(dados.get("valor_sem_desconto"), "Valor à vista sem desconto")
        dd, e3 = _data(dados.get("vencimento_desconto"), "Vencimento com desconto")
        ds, e4 = _data(dados.get("vencimento_sem_desconto"), "Vencimento sem desconto")
        erro = e1 or e2 or e3 or e4
        if erro:
            return None, erro

        parcelas = []
        for i, bruto in enumerate(dados.get("parcelas") or [], start=1):
            venc, ea = _data((bruto or {}).get("vencimento"), f"Parcela {i}")
            val, eb = _valor((bruto or {}).get("valor"), f"Parcela {i}")
            if ea or eb:
                return None, ea or eb
            if venc is None and val is None:
                continue  # linha vazia: ignora
            if venc is None or val is None or val <= 0:
                return None, f"Parcela {i}: informe vencimento e valor."
            parcelas.append({"vencimento": venc, "valor": float(val)})
        if len(parcelas) > IpvaProposta.MAX_PARCELAS:
            return None, f"No máximo {IpvaProposta.MAX_PARCELAS} parcelas."
        for n, p in enumerate(parcelas, start=1):
            p["numero"] = n

        p = (self._s.query(IpvaProposta)
             .filter_by(veiculo_id=veiculo_id, ano_referencia=ano).first())
        if p:
            self._sincronizar_escolha(p)
            if p.opcao_escolhida:
                return None, "O cliente já escolheu uma opção. Desfaça a escolha para editar a proposta."
        else:
            p = IpvaProposta(veiculo_id=veiculo_id, ano_referencia=ano)
            self._s.add(p)
        p.valor_desconto, p.vencimento_desconto = vd, dd
        p.valor_sem_desconto, p.vencimento_sem_desconto = vs, ds
        p.parcelas_json = json.dumps(parcelas)
        self._s.commit()
        return p, ""

    def editar_vencimento(self, proposta_id: int, vencimento: str) -> tuple[bool, str, Optional[dict]]:
        """Edição rápida (aba Vencimentos): altera a data do à vista com desconto."""
        p = self._proposta(proposta_id)
        if not p:
            return False, "Proposta não encontrada.", None
        self._sincronizar_escolha(p)
        if p.opcao_escolhida:
            return False, "O cliente já escolheu uma opção: edite o IPVA lançado.", None
        nova, erro = _data(vencimento, "Vencimento")
        if erro or not nova:
            return False, erro or "Data de vencimento inválida.", None
        antiga = p.vencimento_desconto
        p.vencimento_desconto = nova
        self._s.commit()
        return True, "", {"de": antiga, "para": nova}

    # ── Escolha do cliente ───────────────────────────────────────────────────

    def escolher(self, proposta_id: int, opcao: str) -> tuple[bool, str, Optional[dict]]:
        if opcao not in IpvaProposta.OPCOES:
            return False, "Opção inválida.", None
        p = self._proposta(proposta_id)
        if not p:
            return False, "Proposta não encontrada.", None
        self._sincronizar_escolha(p)
        if p.opcao_escolhida:
            return False, "O cliente já escolheu uma opção para esta proposta.", None
        if self._ipva_do_ano(p.veiculo_id, p.ano_referencia):
            return False, (f"Este veículo já tem IPVA lançado em {p.ano_referencia}. "
                           "Edite ou exclua esse IPVA antes de confirmar a escolha."), None

        if opcao == "parcelado":
            parcelas = p.parcelas()
            if not parcelas:
                return False, "Preencha ao menos uma parcela para escolher o parcelamento.", None
            total = sum((Decimal(str(x["valor"])) for x in parcelas), Decimal("0"))
            ipva = Ipva(
                veiculo_id=p.veiculo_id, ano_referencia=p.ano_referencia, tipo_pagamento="parcelado",
                valor=total, valor_integral=p.valor_sem_desconto, vencimento=parcelas[0]["vencimento"], pago=False,
            )
            hoje = date.today().isoformat()
            for x in parcelas:
                ipva.parcelas.append(IpvaParcela(
                    numero=x["numero"], valor=Decimal(str(x["valor"])), vencimento=x["vencimento"],
                    status="vencido" if x["vencimento"] < hoje else "pendente",
                ))
        elif opcao == "avista_desconto":
            if not p.valor_desconto or not p.vencimento_desconto:
                return False, "Preencha valor e vencimento do à vista com desconto.", None
            pct = None
            if p.valor_sem_desconto and p.valor_sem_desconto > p.valor_desconto:
                pct = ((1 - p.valor_desconto / p.valor_sem_desconto) * 100).quantize(Decimal("0.01"))
            ipva = Ipva(
                veiculo_id=p.veiculo_id, ano_referencia=p.ano_referencia, tipo_pagamento="avista",
                valor=p.valor_desconto, valor_integral=p.valor_sem_desconto, desconto_percentual=pct,
                vencimento=p.vencimento_desconto, pago=False,
            )
        else:  # avista (sem desconto)
            if not p.valor_sem_desconto or not p.vencimento_sem_desconto:
                return False, "Preencha valor e vencimento do à vista sem desconto.", None
            ipva = Ipva(
                veiculo_id=p.veiculo_id, ano_referencia=p.ano_referencia, tipo_pagamento="avista",
                valor=p.valor_sem_desconto, vencimento=p.vencimento_sem_desconto, pago=False,
            )

        self._s.add(ipva)
        self._s.flush()
        p.opcao_escolhida = opcao
        p.ipva_id = ipva.id
        self._s.commit()
        return True, "", {"opcao": opcao, "ipva_id": ipva.id}

    def desfazer_escolha(self, proposta_id: int) -> tuple[bool, str, Optional[dict]]:
        p = self._proposta(proposta_id)
        if not p:
            return False, "Proposta não encontrada.", None
        ipva = self._s.get(Ipva, p.ipva_id) if p.ipva_id else None
        if ipva and self._tem_pagamento(ipva):
            return False, "O IPVA desta escolha já tem pagamento registrado: não dá para desfazer.", None
        anterior = {"opcao": p.opcao_escolhida, "ipva_id": p.ipva_id}
        if ipva:
            self._s.delete(ipva)  # cascade remove as parcelas
        p.opcao_escolhida = None
        p.ipva_id = None
        self._s.commit()
        return True, "", anterior
