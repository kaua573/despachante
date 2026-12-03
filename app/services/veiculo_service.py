"""
Serviço de veículos e seus registros associados (IPVA, licenciamento, multas).
"""
from datetime import date
from typing import Optional
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from app.models.veiculo import Veiculo
from app.models.ipva import Ipva
from app.models.ipva_parcela import IpvaParcela
from app.models.ipva_proposta import IpvaProposta
from app.models.licenciamento import Licenciamento
from app.models.multa import Multa
from app.services.base import TenantService


class VeiculoService(TenantService):
    def __init__(self, session: Session, escritorio_id: int) -> None:
        super().__init__(session, escritorio_id)

    # ── Veículos ────────────────────────────────────────────────────────────

    def listar_por_cliente(self, cliente_id: int) -> list[Veiculo]:
        return (
            self.scoped(Veiculo)
            .filter_by(cliente_id=cliente_id)
            .order_by(Veiculo.placa)
            .all()
        )

    def obter(self, veiculo_id: int) -> Optional[Veiculo]:
        return self.scoped(Veiculo).filter_by(id=veiculo_id).first()

    def placa_em_uso(self, placa: str, ignorar_id: Optional[int] = None) -> bool:
        """
        Só considera conflito entre veículos que NÃO estão marcados como
        vendidos — a mesma placa pode voltar a ser cadastrada depois de uma
        revenda, sem que o registro antigo (histórico) bloqueie o novo.
        """
        if not placa:
            return False
        q = self.scoped(Veiculo).filter(Veiculo.placa == placa, Veiculo.situacao != "vendido")
        if ignorar_id:
            q = q.filter(Veiculo.id != ignorar_id)
        return self._s.query(q.exists()).scalar()

    def criar(self, dados: dict) -> tuple[Optional[Veiculo], str]:
        placa = dados["placa"].upper()
        if self.placa_em_uso(placa):
            return None, "Já existe um veículo ativo cadastrado com esta placa."
        v = Veiculo(
            escritorio_id=self.escritorio_id,
            cliente_id=dados["cliente_id"],
            placa=placa,
            renavam=dados.get("renavam", ""),
            proprietario=dados.get("proprietario", ""),
            marca_modelo=dados.get("marca_modelo", ""),
            situacao=dados.get("situacao", "ativo"),
            especie=dados.get("especie", "passeio"),
            observacao=dados.get("observacao", ""),
        )
        self._s.add(v)
        try:
            self._s.commit()
        except IntegrityError:
            self._s.rollback()
            return None, "Já existe um veículo ativo cadastrado com esta placa."
        return v, ""

    def atualizar(self, veiculo_id: int, dados: dict) -> tuple[bool, str]:
        v = self.obter(veiculo_id)
        if not v:
            return False, "Veículo não encontrado."
        placa = dados["placa"].upper()
        situacao = dados.get("situacao", "ativo")
        if situacao != "vendido" and self.placa_em_uso(placa, ignorar_id=veiculo_id):
            return False, "Já existe um veículo ativo cadastrado com esta placa."
        v.placa = placa
        v.renavam = dados.get("renavam", "")
        v.proprietario = dados.get("proprietario", "")
        v.marca_modelo = dados.get("marca_modelo", "")
        v.situacao = situacao
        v.especie = dados.get("especie", "passeio")
        v.observacao = dados.get("observacao", "")
        try:
            self._s.commit()
        except IntegrityError:
            self._s.rollback()
            return False, "Já existe um veículo ativo cadastrado com esta placa."
        return True, ""

    def excluir(self, veiculo_id: int) -> tuple[bool, str]:
        v = self.obter(veiculo_id)
        if not v:
            return False, "Veículo não encontrado."
        self._s.delete(v)
        self._s.commit()
        return True, ""

    # ── IPVA / Licenciamento / Multas ─────────────────────────────────────
    # Nenhum desses três models tem escritorio_id próprio — pertencem a um
    # Veiculo, que já é escopado. Todo acesso por id passa por
    # `_registro_escopado()`, que faz JOIN até Veiculo e confere o
    # escritorio ali: sem isso, um usuário do escritório B poderia acessar
    # um IPVA do escritório A só adivinhando o id sequencial (o registro em
    # si não sabe de quem é, só o veículo dono dele sabe).

    def _query_registro_escopada(self, modelo):
        return self._s.query(modelo).join(Veiculo, modelo.veiculo_id == Veiculo.id).filter(
            Veiculo.escritorio_id == self.escritorio_id
        )

    def obter_ipva(self, ipva_id: int) -> Optional[Ipva]:
        return self._query_registro_escopada(Ipva).filter(Ipva.id == ipva_id).first()

    def obter_licenciamento(self, lid: int) -> Optional[Licenciamento]:
        return self._query_registro_escopada(Licenciamento).filter(Licenciamento.id == lid).first()

    def obter_multa(self, mid: int) -> Optional[Multa]:
        return self._query_registro_escopada(Multa).filter(Multa.id == mid).first()

    def listar_ipva(self, veiculo_id: int) -> list[Ipva]:
        return (
            self._query_registro_escopada(Ipva)
            .filter(Ipva.veiculo_id == veiculo_id)
            .order_by(Ipva.ano_referencia.desc())
            .all()
        )

    def criar_ipva(self, dados: dict) -> Optional[Ipva]:
        return self._criar_registro(Ipva, dados)

    def atualizar_ipva(self, ipva_id: int, dados: dict) -> tuple[bool, str]:
        return self._atualizar_registro(Ipva, ipva_id, dados)

    def excluir_ipva(self, ipva_id: int) -> tuple[bool, str]:
        return self._excluir_registro(Ipva, ipva_id)

    # ── Licenciamento ───────────────────────────────────────────────────────

    def listar_licenciamento(self, veiculo_id: int) -> list[Licenciamento]:
        return (
            self._query_registro_escopada(Licenciamento)
            .filter(Licenciamento.veiculo_id == veiculo_id)
            .order_by(Licenciamento.ano_referencia.desc())
            .all()
        )

    def criar_licenciamento(self, dados: dict) -> Optional[Licenciamento]:
        return self._criar_registro(Licenciamento, dados)

    def atualizar_licenciamento(self, lid: int, dados: dict) -> tuple[bool, str]:
        return self._atualizar_registro(Licenciamento, lid, dados)

    def excluir_licenciamento(self, lid: int) -> tuple[bool, str]:
        return self._excluir_registro(Licenciamento, lid)

    # ── Visão de vencimentos (tela do cliente) ──────────────────────────────

    @staticmethod
    def _status_vencimento(vencimento: Optional[str], pago: bool, hoje: date) -> dict:
        """Status de um vencimento para exibição: pago | vencido | a_vencer | no_prazo | sem_data."""
        if pago:
            return {"status": "pago", "dias": None}
        try:
            dias = (date.fromisoformat(vencimento or "") - hoje).days
        except ValueError:
            return {"status": "sem_data", "dias": None}
        if dias < 0:
            return {"status": "vencido", "dias": dias}
        return {"status": "a_vencer" if dias <= 30 else "no_prazo", "dias": dias}

    def _resumo_ipva(self, ipva: Optional[Ipva], hoje: date) -> Optional[dict]:
        if not ipva:
            return None
        parcelas = list(ipva.parcelas) if (ipva.tipo_pagamento or "avista") == "parcelado" else []
        if not parcelas:
            return {
                "id": ipva.id, "parcela_id": None, "parcela": None,
                "vencimento": ipva.vencimento or "", "pago": bool(ipva.pago),
                **self._status_vencimento(ipva.vencimento, bool(ipva.pago), hoje),
            }
        # Parcelado: mostra a próxima parcela em aberto (ou a última, se tudo foi pago).
        em_aberto = [p for p in parcelas if p.status != "pago"]
        alvo = em_aberto[0] if em_aberto else parcelas[-1]
        pago = not em_aberto
        return {
            "id": ipva.id, "parcela_id": alvo.id, "parcela": f"{alvo.numero}/{len(parcelas)}",
            "vencimento": alvo.vencimento or "", "pago": pago,
            **self._status_vencimento(alvo.vencimento, pago, hoje),
        }

    def _resumo_proposta(self, proposta: IpvaProposta, hoje: date) -> dict:
        """IPVA ainda em proposta (cliente não escolheu): mostra a data do à vista com desconto."""
        venc = (proposta.vencimento_desconto or proposta.vencimento_sem_desconto
                or next((p.get("vencimento") for p in proposta.parcelas() if p.get("vencimento")), "") or "")
        dias = self._status_vencimento(venc, False, hoje)["dias"]
        return {
            "id": None, "parcela_id": None, "parcela": None, "proposta_id": proposta.id,
            "vencimento": venc, "pago": False, "status": "aguardando", "dias": dias,
        }

    def listar_vencimentos(self, cliente_id: int, ano: int) -> list[dict]:
        """Um item por veículo do cliente, com o IPVA e o licenciamento do ano `ano`."""
        veiculos = self.listar_por_cliente(cliente_id)
        ids = [v.id for v in veiculos]
        ipvas, licencas, propostas = {}, {}, {}
        if ids:
            for r in (self._query_registro_escopada(IpvaProposta)
                      .filter(IpvaProposta.veiculo_id.in_(ids), IpvaProposta.ano_referencia == ano).all()):
                propostas[r.veiculo_id] = r
            for r in (self._query_registro_escopada(Ipva)
                      .filter(Ipva.veiculo_id.in_(ids), Ipva.ano_referencia == ano)
                      .order_by(Ipva.id).all()):
                ipvas[r.veiculo_id] = r
            for r in (self._query_registro_escopada(Licenciamento)
                      .filter(Licenciamento.veiculo_id.in_(ids), Licenciamento.ano_referencia == ano)
                      .order_by(Licenciamento.id).all()):
                licencas[r.veiculo_id] = r
        hoje = date.today()
        itens = []
        for v in veiculos:
            lic = licencas.get(v.id)
            ipva = self._resumo_ipva(ipvas.get(v.id), hoje)
            if ipva is None and v.id in propostas:
                ipva = self._resumo_proposta(propostas[v.id], hoje)
            itens.append({
                **v.to_dict(),
                "ipva": ipva,
                "licenciamento": None if not lic else {
                    "id": lic.id, "vencimento": lic.vencimento or "", "pago": bool(lic.pago),
                    **self._status_vencimento(lic.vencimento, bool(lic.pago), hoje),
                },
            })
        return itens

    def atualizar_situacao(self, veiculo_id: int, situacao: str) -> tuple[bool, str]:
        """Troca só a situação do veículo (edição rápida na tela de vencimentos)."""
        if situacao not in Veiculo.SITUACOES:
            return False, "Situação inválida."
        v = self.obter(veiculo_id)
        if not v:
            return False, "Veículo não encontrado."
        if situacao != "vendido" and self.placa_em_uso(v.placa, ignorar_id=veiculo_id):
            return False, "Já existe um veículo ativo cadastrado com esta placa."
        v.situacao = situacao
        try:
            self._s.commit()
        except IntegrityError:
            self._s.rollback()
            return False, "Já existe um veículo ativo cadastrado com esta placa."
        return True, ""

    def editar_vencimento_registro(self, modelo, obj_id: int, vencimento: str) -> tuple[bool, str, Optional[dict]]:
        """
        Altera só a data de vencimento de um IPVA à vista ou de um licenciamento
        ainda não pagos, sem mexer nos demais campos (valor, observação etc.).
        Retorna (ok, erro, {"de": data_antiga, "para": data_nova}).
        """
        obj = self._query_registro_escopada(modelo).filter(modelo.id == obj_id).first()
        if not obj:
            return False, "Registro não encontrado.", None
        if obj.pago:
            return False, "Registro já quitado: o vencimento não pode ser alterado.", None
        if modelo is Ipva and (obj.tipo_pagamento or "avista") == "parcelado":
            return False, "IPVA parcelado: altere o vencimento da parcela.", None
        try:
            nova = date.fromisoformat(str(vencimento or "").strip())
        except ValueError:
            return False, "Data de vencimento inválida.", None
        if not 2000 <= nova.year <= 2100:
            return False, "Ano do vencimento inválido (use entre 2000 e 2100).", None
        antiga = obj.vencimento
        obj.vencimento = nova.isoformat()
        self._s.commit()
        return True, "", {"de": antiga, "para": obj.vencimento}

    # ── Multas ──────────────────────────────────────────────────────────────

    def listar_multas(self, veiculo_id: int) -> list[Multa]:
        return (
            self._query_registro_escopada(Multa)
            .filter(Multa.veiculo_id == veiculo_id)
            .order_by(Multa.data_infracao.desc())
            .all()
        )

    def criar_multa(self, dados: dict) -> Optional[Multa]:
        return self._criar_registro(Multa, dados)

    def atualizar_multa(self, mid: int, dados: dict) -> tuple[bool, str]:
        return self._atualizar_registro(Multa, mid, dados)

    def excluir_multa(self, mid: int) -> tuple[bool, str]:
        return self._excluir_registro(Multa, mid)

    # ── Helpers internos (DRY para os três tipos de registro) ───────────────

    def _criar_registro(self, modelo, dados: dict):
        # dados["veiculo_id"] precisa ser de um veículo do escritório atual —
        # se não for (id de outro escritório, ou inexistente), nem cria.
        veiculo = self.obter(dados["veiculo_id"])
        if not veiculo:
            return None

        campos_comuns = {
            "veiculo_id": veiculo.id,
            "valor": dados.get("valor") or None,
            "vencimento": dados.get("vencimento") or None,
            "pago": bool(int(dados.get("pago", 0))),
            "data_pagamento": dados.get("data_pagamento") or None,
            "observacao": dados.get("observacao", ""),
        }
        if modelo in (Ipva, Licenciamento):
            campos_comuns["ano_referencia"] = dados["ano_referencia"]
        if modelo is Ipva:
            campos_comuns["tipo_pagamento"] = dados.get("tipo_pagamento") or "avista"
            campos_comuns["valor_integral"] = dados.get("valor_integral") or None
            campos_comuns["desconto_percentual"] = dados.get("desconto_percentual") or None
        elif modelo is Multa:
            campos_comuns.update({
                "auto_infracao": dados.get("auto_infracao", ""),
                "data_infracao": dados.get("data_infracao") or None,
                "descricao": dados.get("descricao", ""),
            })
        obj = modelo(**campos_comuns)
        self._s.add(obj)
        self._s.commit()
        return obj

    def _atualizar_registro(self, modelo, obj_id: int, dados: dict) -> tuple[bool, str]:
        obj = self._query_registro_escopada(modelo).filter(modelo.id == obj_id).first()
        if not obj:
            return False, "Registro não encontrado."

        # IPVA parcelado: pago/data_pagamento são controlados pela quitação de
        # parcelas (IpvaService), não pelo formulário básico de edição.
        eh_ipva_parcelado = modelo is Ipva and (dados.get("tipo_pagamento") or obj.tipo_pagamento) == "parcelado"

        obj.valor = dados.get("valor") or None
        obj.vencimento = dados.get("vencimento") or None
        if not eh_ipva_parcelado:
            obj.pago = bool(int(dados.get("pago", 0)))
            obj.data_pagamento = dados.get("data_pagamento") or None
        obj.observacao = dados.get("observacao", "")
        if modelo in (Ipva, Licenciamento):
            obj.ano_referencia = dados["ano_referencia"]
        if modelo is Ipva:
            obj.tipo_pagamento = dados.get("tipo_pagamento") or obj.tipo_pagamento or "avista"
            obj.valor_integral = dados.get("valor_integral") or None
            obj.desconto_percentual = dados.get("desconto_percentual") or None
        elif modelo is Multa:
            obj.auto_infracao = dados.get("auto_infracao", "")
            obj.data_infracao = dados.get("data_infracao") or None
            obj.descricao = dados.get("descricao", "")
        self._s.commit()
        return True, ""

    def _excluir_registro(self, modelo, obj_id: int) -> tuple[bool, str]:
        obj = self._query_registro_escopada(modelo).filter(modelo.id == obj_id).first()
        if not obj:
            return False, "Registro não encontrado."
        self._s.delete(obj)
        self._s.commit()
        return True, ""
