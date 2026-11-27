"""
Testes da aba "Vencimentos" dentro do cliente: listagem de IPVA/licenciamento
do ano por veículo, edição rápida de datas e de situação, e escopo por escritório.
"""
import os
import tempfile
from datetime import date, timedelta

import pytest

_DB_FILE = os.path.join(tempfile.mkdtemp(prefix="despachante-teste-"), "venc.db")
os.environ["DATABASE_URL"] = f"sqlite:///{_DB_FILE}"
os.environ.setdefault("FLASK_ENV", "development")

CPF = "11144477735"
ANO = date.today().year


@pytest.fixture(scope="module")
def app():
    from app import create_app
    app = create_app("development")
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    yield app


@pytest.fixture()
def client(app):
    from app import db, aplicar_migracoes_leves
    from app.models.escritorio import Escritorio
    from app.services.configuracao_service import ConfiguracaoService
    from app.services.auth_service import AuthService

    with app.app_context():
        db.drop_all()
        db.create_all()
        aplicar_migracoes_leves(app)
        esc = db.session.get(Escritorio, 1)
        esc.slug, esc.nome = "escritorio-a", "Escritório A"
        db.session.commit()
        ConfiguracaoService(db.session, esc.id).seed_defaults()
        AuthService(db.session).seed_admin(esc.id)

    c = app.test_client()
    c.post("/e/escritorio-a/login", data={"nome_usuario": "admin", "senha": "admin123"})
    c.post("/trocar-senha", data={"nova_senha": "SenhaA12345", "confirmar_senha": "SenhaA12345"})
    return c


def _cliente(c):
    r = c.post("/api/clientes", json={"nome": "Fulano", "tipo_pessoa": "PF", "cpf": CPF,
                                      "telefone": "11999998888", "email": "", "observacao": ""})
    assert r.status_code == 200, r.get_json()
    return c.get("/api/clientes").get_json()[0]["id"]


def _veiculo(c, cid, placa="ABC1D23"):
    r = c.post("/api/veiculos", json={"cliente_id": cid, "placa": placa, "especie": "passeio",
                                      "situacao": "ativo", "marca_modelo": "Gol",
                                      "renavam": "12345678901", "proprietario": "Fulano"})
    assert r.status_code == 200, r.get_json()
    return [v for v in c.get(f"/api/clientes/{cid}/veiculos").get_json() if v["placa"] == placa][0]["id"]


def _venc(c, cid, ano=ANO):
    return c.get(f"/api/clientes/{cid}/vencimentos?ano={ano}").get_json()


def test_pagina_tem_aba_de_vencimentos(client):
    cid = _cliente(client)
    html = client.get(f"/clientes/{cid}/veiculos").get_data(as_text=True)
    assert 'id="aba-vencimentos"' in html and 'id="view-vencimentos"' in html


def test_lista_veiculo_sem_lancamentos(client):
    cid = _cliente(client)
    _veiculo(client, cid)
    item = _venc(client, cid)["itens"][0]
    assert item["placa"] == "ABC1D23" and item["renavam"] and item["marca_modelo"]
    assert item["ipva"] is None and item["licenciamento"] is None


def test_lanca_e_edita_vencimento_avista(client):
    cid = _cliente(client)
    vid = _veiculo(client, cid)
    venc = (date.today() + timedelta(days=10)).isoformat()
    for url in ("/api/ipva", "/api/licenciamento"):
        assert client.post(url, json={"veiculo_id": vid, "ano_referencia": ANO, "vencimento": venc}).status_code == 200
    item = _venc(client, cid)["itens"][0]
    assert item["ipva"]["status"] == "a_vencer" and item["licenciamento"]["vencimento"] == venc

    nova = (date.today() - timedelta(days=3)).isoformat()
    assert client.put(f"/api/ipva/{item['ipva']['id']}/vencimento", json={"vencimento": nova}).status_code == 200
    assert client.put(f"/api/licenciamento/{item['licenciamento']['id']}/vencimento", json={"vencimento": "lixo"}).status_code == 400
    item = _venc(client, cid)["itens"][0]
    assert item["ipva"]["vencimento"] == nova and item["ipva"]["status"] == "vencido"
    assert item["licenciamento"]["vencimento"] == venc  # inválida: não alterou


def test_editar_so_a_data_preserva_valor(client):
    cid = _cliente(client)
    vid = _veiculo(client, cid)
    client.post("/api/licenciamento", json={"veiculo_id": vid, "ano_referencia": ANO, "valor": 150.5,
                                            "vencimento": f"{ANO}-12-01", "observacao": "obs"})
    lid = _venc(client, cid)["itens"][0]["licenciamento"]["id"]
    client.put(f"/api/licenciamento/{lid}/vencimento", json={"vencimento": f"{ANO}-12-15"})
    reg = client.get(f"/api/veiculos/{vid}/licenciamento").get_json()[0]
    assert reg["valor"] == 150.5 and reg["observacao"] == "obs" and reg["vencimento"] == f"{ANO}-12-15"


def test_pago_nao_aceita_nova_data(client):
    cid = _cliente(client)
    vid = _veiculo(client, cid)
    client.post("/api/licenciamento", json={"veiculo_id": vid, "ano_referencia": ANO, "vencimento": f"{ANO}-12-01"})
    lid = _venc(client, cid)["itens"][0]["licenciamento"]["id"]
    assert client.post(f"/api/licenciamento/{lid}/quitar").status_code == 200
    assert _venc(client, cid)["itens"][0]["licenciamento"]["status"] == "pago"
    assert client.put(f"/api/licenciamento/{lid}/vencimento", json={"vencimento": f"{ANO}-12-20"}).status_code == 400


def test_ipva_parcelado_mostra_proxima_parcela(client):
    cid = _cliente(client)
    vid = _veiculo(client, cid)
    client.post("/api/ipva", json={"veiculo_id": vid, "ano_referencia": ANO, "valor": 300.0,
                                   "vencimento": f"{ANO}-01-10", "tipo_pagamento": "parcelado"})
    iid = client.get(f"/api/veiculos/{vid}/ipva").get_json()[0]["id"]
    primeira = (date.today() + timedelta(days=20)).isoformat()
    client.post(f"/api/ipva/{iid}/parcelas/gerar", json={"num_parcelas": 3, "valor_total": 300.0, "data_primeira": primeira})
    ipva = _venc(client, cid)["itens"][0]["ipva"]
    assert ipva["parcela"] == "1/3" and ipva["vencimento"] == primeira and ipva["parcela_id"]
    # avista-endpoint recusa IPVA parcelado
    assert client.put(f"/api/ipva/{iid}/vencimento", json={"vencimento": primeira}).status_code == 400
    # a parcela é editada pelo endpoint próprio
    nova = (date.today() + timedelta(days=40)).isoformat()
    assert client.put(f"/api/ipva/parcelas/{ipva['parcela_id']}/vencimento", json={"vencimento": nova}).status_code == 200
    assert _venc(client, cid)["itens"][0]["ipva"]["vencimento"] == nova
    # quitar a 1ª faz a vista passar para a 2ª parcela
    client.post(f"/api/ipva/parcelas/{ipva['parcela_id']}/quitar")
    assert _venc(client, cid)["itens"][0]["ipva"]["parcela"] == "2/3"


def test_editar_situacao_rapida(client):
    cid = _cliente(client)
    vid = _veiculo(client, cid)
    assert client.put(f"/api/veiculos/{vid}/situacao", json={"situacao": "pendencia_adm"}).status_code == 200
    assert _venc(client, cid)["itens"][0]["situacao"] == "pendencia_adm"
    assert client.put(f"/api/veiculos/{vid}/situacao", json={"situacao": "inexistente"}).status_code == 400
    v = client.get(f"/api/clientes/{cid}/veiculos").get_json()[0]
    assert v["placa"] == "ABC1D23" and v["marca_modelo"] == "Gol"  # demais campos intactos


def test_isolamento_entre_escritorios(app, client):
    from app import db
    from app.models.escritorio import Escritorio
    from app.services.auth_service import AuthService
    from app.services.configuracao_service import ConfiguracaoService

    cid = _cliente(client)
    vid = _veiculo(client, cid)
    client.post("/api/licenciamento", json={"veiculo_id": vid, "ano_referencia": ANO, "vencimento": f"{ANO}-12-01"})
    lid = _venc(client, cid)["itens"][0]["licenciamento"]["id"]

    with app.app_context():
        esc = Escritorio(nome="Escritório B", slug="escritorio-b")
        db.session.add(esc)
        db.session.commit()
        ConfiguracaoService(db.session, esc.id).seed_defaults()
        AuthService(db.session).seed_admin(esc.id)
    b = app.test_client()
    b.post("/e/escritorio-b/login", data={"nome_usuario": "admin", "senha": "admin123"})
    b.post("/trocar-senha", data={"nova_senha": "SenhaB12345", "confirmar_senha": "SenhaB12345"})

    assert b.get(f"/api/clientes/{cid}/vencimentos").status_code == 404
    assert b.put(f"/api/licenciamento/{lid}/vencimento", json={"vencimento": f"{ANO}-12-30"}).status_code == 400
    assert b.put(f"/api/veiculos/{vid}/situacao", json={"situacao": "baixado"}).status_code == 400
    assert _venc(client, cid)["itens"][0]["licenciamento"]["vencimento"] == f"{ANO}-12-01"
