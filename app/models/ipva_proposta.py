import json
from datetime import datetime
from app import db


class IpvaProposta(db.Model):
    """
    Proposta de IPVA enviada ao cliente no começo do ano: valor e vencimento
    à vista COM desconto, à vista SEM desconto e as parcelas (até 5).

    Fica numa tabela própria, separada de `ipva`, de propósito: enquanto o
    cliente não escolhe uma opção, a proposta não gera pendência nem aparece
    em dashboard/relatórios. Quando a escolha é confirmada, o sistema cria o
    registro de IPVA normal (à vista ou parcelado) a partir dela.
    """
    __tablename__ = "ipva_proposta"

    OPCOES = ("avista_desconto", "avista", "parcelado")
    MAX_PARCELAS = 5

    id = db.Column(db.Integer, primary_key=True)
    veiculo_id = db.Column(db.Integer, db.ForeignKey("veiculos.id"), nullable=False, index=True)
    ano_referencia = db.Column(db.Integer, nullable=False)

    valor_desconto = db.Column(db.Numeric(10, 2))
    vencimento_desconto = db.Column(db.String(10))        # ISO YYYY-MM-DD
    valor_sem_desconto = db.Column(db.Numeric(10, 2))
    vencimento_sem_desconto = db.Column(db.String(10))    # ISO YYYY-MM-DD
    # JSON: [{"numero": 1, "vencimento": "YYYY-MM-DD", "valor": 120.32}, ...]
    parcelas_json = db.Column(db.Text)

    # None = cliente ainda não escolheu; senão uma das OPCOES.
    opcao_escolhida = db.Column(db.String(20))
    # Id do IPVA criado ao confirmar a escolha (sem FK de propósito: se esse
    # IPVA for excluído em outra tela, a proposta volta a ficar "sem escolha").
    ipva_id = db.Column(db.Integer)

    criado_em = db.Column(db.DateTime, default=datetime.now)
    atualizado_em = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    __table_args__ = (
        db.UniqueConstraint("veiculo_id", "ano_referencia", name="uq_ipva_proposta_veiculo_ano"),
    )

    def parcelas(self) -> list[dict]:
        try:
            lista = json.loads(self.parcelas_json or "[]")
        except ValueError:
            return []
        return lista if isinstance(lista, list) else []

    def to_dict(self) -> dict:
        num = lambda v: float(v) if v is not None else None
        return {
            "id": self.id,
            "veiculo_id": self.veiculo_id,
            "ano_referencia": self.ano_referencia,
            "valor_desconto": num(self.valor_desconto),
            "vencimento_desconto": self.vencimento_desconto or "",
            "valor_sem_desconto": num(self.valor_sem_desconto),
            "vencimento_sem_desconto": self.vencimento_sem_desconto or "",
            "parcelas": self.parcelas(),
            "opcao_escolhida": self.opcao_escolhida or "",
            "ipva_id": self.ipva_id,
        }
