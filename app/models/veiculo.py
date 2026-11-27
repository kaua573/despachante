from datetime import datetime
from app import db


class Veiculo(db.Model):
    __tablename__ = "veiculos"

    # Situações possíveis de um veículo, e quais delas contam como "em uso"
    # para fins de gerar pendência/notificação (Painel, Central de
    # Pendências, Previsão de Vencimentos, Panorama). "pendente" (doc./
    # regularização em andamento, ex.: transferência) conta como ativo por
    # decisão do escritório. "pendencia_adm" também conta como ativo; só
    # "desativado", "baixado" e "vendido" ficam de fora.
    SITUACOES_ATIVAS = ("ativo", "pendente", "pendencia_adm")

    # Todas as situações possíveis, na ordem em que aparecem nos filtros e
    # formulários, e o rótulo exibido para cada uma. "baixado" (veículo com
    # baixa de registro) fica fora de SITUACOES_ATIVAS, como "desativado" e
    # "vendido": não gera pendência nem notificação.
    SITUACOES = ("ativo", "pendente", "pendencia_adm", "desativado", "baixado", "vendido")
    SITUACAO_LABEL = {
        "ativo":         "Ativo",
        "pendente":      "Pendente",
        "pendencia_adm": "Pendência adm.",
        "desativado":    "Desativado",
        "baixado":       "Baixado",
        "vendido":       "Vendido",
    }

    id = db.Column(db.Integer, primary_key=True)
    # Redundante em relação a cliente.escritorio_id de propósito: permite
    # filtrar veículos por escritório direto (WHERE escritorio_id = X), sem
    # precisar de JOIN em clientes em cada uma das dezenas de queries que
    # tocam este model. Ver escritorio_service.py para como isso é mantido
    # sincronizado na criação/edição.
    escritorio_id = db.Column(db.Integer, db.ForeignKey("escritorios.id"), nullable=False, index=True)
    cliente_id = db.Column(db.Integer, db.ForeignKey("clientes.id"), nullable=False)
    placa = db.Column(db.String(10), nullable=False, index=True)
    renavam = db.Column(db.String(20))
    proprietario = db.Column(db.String(200))
    marca_modelo = db.Column(db.String(100))
    situacao = db.Column(db.String(20), default="ativo")
    especie = db.Column(db.String(20), default="passeio")
    observacao = db.Column(db.Text)
    criado_em = db.Column(db.DateTime, default=datetime.now)

    ipva_list = db.relationship("Ipva", backref="veiculo", lazy=True, cascade="all, delete-orphan")
    licenciamentos = db.relationship("Licenciamento", backref="veiculo", lazy=True, cascade="all, delete-orphan")
    multas = db.relationship("Multa", backref="veiculo", lazy=True, cascade="all, delete-orphan")
    ipva_propostas = db.relationship("IpvaProposta", backref="veiculo", lazy=True, cascade="all, delete-orphan")

    __table_args__ = (
        # Único só ENTRE veículos não vendidos — uma placa não pode estar
        # cadastrada duas vezes como ativa/desativada ao mesmo tempo, mas o
        # sistema permite marcar um veículo como "vendido" e cadastrar a
        # mesma placa de novo depois (revenda), sem que a placa antiga
        # (histórico) bloqueie o cadastro novo.
        db.Index(
            "uq_veiculo_placa_ativo", "escritorio_id", "placa", unique=True,
            sqlite_where=db.text("situacao != 'vendido'"),
            postgresql_where=db.text("situacao != 'vendido'"),
        ),
    )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "cliente_id": self.cliente_id,
            "placa": self.placa,
            "renavam": self.renavam or "",
            "proprietario": self.proprietario or "",
            "marca_modelo": self.marca_modelo or "",
            "situacao": self.situacao or "ativo",
            "especie": self.especie or "passeio",
            "observacao": self.observacao or "",
        }
