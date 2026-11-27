"""
Proposta de IPVA: opções (à vista com/sem desconto e parcelado) por veículo/ano,
escolha do cliente que lança o IPVA real, integração com a aba Vencimentos e
opção "Proposta de IPVA" no PDF do cliente.
"""
import os
import tempfile
from datetime import date, timedelta

import pytest

_DB_FILE = os.path.join(tempfile.mkdtemp(prefix="despachante-teste-"), "prop.db")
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


def _d(dias):
    return (date.today() + timedelta(days=dias)).isoformat()


def _payload(**extra):
    base = {
        "ano_referencia": ANO,
        "valor_desconto": "466.84", "vencimento_desconto": _d(20),
        "valor_sem_desconto": "481.28", "vencimento_sem_desconto": _d(50),
        "parcelas": [
            {"vencimento": _d(30), "valor": "160.43"},
            {"vencimento": _d(60), "valor": "160.43"},
            {"vencimento": _d(90), "valor": "160.42"},
            {"vencimento": "", "valor": ""},
            {"vencimento": "", "valor": ""},
        ],
    }
    base.update(extra)
    return base


def _itens(c, cid):
    return c.get(f"/api/clientes/{cid}/ipva-propostas?ano={ANO}").get_json()["itens"]


def _proposta_salva(c):
    cid = _cliente(c)
    vid = _veiculo(c, cid)
    r = c.put(f"/api/veiculos/{vid}/ipva-proposta", json=_payload())
    assert r.status_code == 200, r.get_json()
    return cid, vid, r.get_json()["proposta"]


def test_pagina_abre(client):
    cid = _cliente(client)
    html = client.get(f"/clientes/{cid}/ipva-proposta").get_data(as_text=True)
    assert "Proposta de IPVA" in html and "Baixar PDF do cliente" in html
    assert "/ipva-proposta" in client.get(f"/clientes/{cid}/veiculos").get_data(as_text=True)


def test_salvar_proposta_e_reabrir(client):
    cid, vid, p = _proposta_salva(client)
    assert p["valor_desconto"] == 466.84 and p["valor_sem_desconto"] == 481.28
    assert [x["numero"] for x in p["parcelas"]] == [1, 2, 3]  # linhas vazias ignoradas
    item = _itens(client, cid)[0]
    assert item["placa"] == "ABC1D23" and item["proposta"]["id"] == p["id"] and not item["ipva_existente"]
    # editar de novo (sem escolha) atualiza a mesma proposta
    r = client.put(f"/api/veiculos/{vid}/ipva-proposta", json=_payload(valor_desconto="400,00"))
    assert r.status_code == 200 and r.get_json()["proposta"]["id"] == p["id"]
    assert r.get_json()["proposta"]["valor_desconto"] == 400.0


def test_validacoes(client):
    cid = _cliente(client)
    vid = _veiculo(client, cid)
    put = lambda **kw: client.put(f"/api/veiculos/{vid}/ipva-proposta", json=_payload(**kw))
    assert put(vencimento_desconto="31/12/2026").status_code == 400
    assert put(valor_desconto="abc").status_code == 400
    assert put(valor_desconto="-5").status_code == 400
    assert put(parcelas=[{"vencimento": _d(5), "valor": ""}]).status_code == 400
    assert put(parcelas=[{"vencimento": _d(i), "valor": "10"} for i in range(1, 7)]).status_code == 400
    assert put(ano_referencia="x").status_code == 400
    assert _itens(client, cid)[0]["proposta"] is None  # nada foi gravado


def test_proposta_pendente_nao_gera_pendencia_nem_ipva(client, app):
    cid, vid, _ = _proposta_salva(client)
    assert client.get(f"/api/veiculos/{vid}/ipva").get_json() == []
    from app import db
    from app.models.ipva import Ipva
    with app.app_context():
        assert db.session.query(Ipva).count() == 0


def test_aba_vencimentos_mostra_e_edita_proposta(client):
    cid, vid, p = _proposta_salva(client)
    item = client.get(f"/api/clientes/{cid}/vencimentos?ano={ANO}").get_json()["itens"][0]
    assert item["ipva"]["status"] == "aguardando" and item["ipva"]["vencimento"] == _d(20)
    assert item["ipva"]["proposta_id"] == p["id"]
    r = client.put(f"/api/ipva-propostas/{p['id']}/vencimento", json={"vencimento": _d(25)})
    assert r.status_code == 200
    assert _itens(client, cid)[0]["proposta"]["vencimento_desconto"] == _d(25)
    assert client.put(f"/api/ipva-propostas/{p['id']}/vencimento", json={"vencimento": "lixo"}).status_code == 400


def test_escolher_avista_com_desconto(client):
    cid, vid, p = _proposta_salva(client)
    assert client.post(f"/api/ipva-propostas/{p['id']}/escolher", json={"opcao": "avista_desconto"}).status_code == 200
    ipva = client.get(f"/api/veiculos/{vid}/ipva").get_json()
    assert len(ipva) == 1
    i = ipva[0]
    assert i["tipo_pagamento"] == "avista" and i["valor"] == 466.84 and i["valor_integral"] == 481.28
    assert i["vencimento"] == _d(20) and i["pago"] is False and i["desconto_percentual"] == 3.0
    assert _itens(client, cid)[0]["proposta"]["opcao_escolhida"] == "avista_desconto"
    # a aba Vencimentos agora mostra o IPVA real
    v = client.get(f"/api/clientes/{cid}/vencimentos?ano={ANO}").get_json()["itens"][0]["ipva"]
    assert v["status"] == "a_vencer" and v["id"] == i["id"] and "proposta_id" not in v
    # proposta travada e não escolhe duas vezes
    assert client.put(f"/api/veiculos/{vid}/ipva-proposta", json=_payload()).status_code == 400
    assert client.post(f"/api/ipva-propostas/{p['id']}/escolher", json={"opcao": "avista"}).status_code == 400


def test_escolher_avista_sem_desconto(client):
    cid, vid, p = _proposta_salva(client)
    assert client.post(f"/api/ipva-propostas/{p['id']}/escolher", json={"opcao": "avista"}).status_code == 200
    i = client.get(f"/api/veiculos/{vid}/ipva").get_json()[0]
    assert i["valor"] == 481.28 and i["vencimento"] == _d(50) and i["desconto_percentual"] is None


def test_escolher_parcelado_cria_parcelas_reais(client):
    cid, vid, p = _proposta_salva(client)
    assert client.post(f"/api/ipva-propostas/{p['id']}/escolher", json={"opcao": "parcelado"}).status_code == 200
    i = client.get(f"/api/veiculos/{vid}/ipva").get_json()[0]
    assert i["tipo_pagamento"] == "parcelado" and i["num_parcelas"] == 3 and i["valor"] == 481.28
    parcelas = client.get(f"/api/ipva/{i['id']}/parcelas").get_json()["parcelas"]
    assert [x["valor"] for x in parcelas] == [160.43, 160.43, 160.42]
    assert [x["vencimento"] for x in parcelas] == [_d(30), _d(60), _d(90)]
    # a aba Vencimentos mostra a 1ª parcela em aberto
    v = client.get(f"/api/clientes/{cid}/vencimentos?ano={ANO}").get_json()["itens"][0]["ipva"]
    assert v["parcela"] == "1/3" and v["vencimento"] == _d(30)


def test_escolha_exige_dados_da_opcao(client):
    cid = _cliente(client)
    vid = _veiculo(client, cid)
    p = client.put(f"/api/veiculos/{vid}/ipva-proposta",
                   json={"ano_referencia": ANO, "valor_desconto": "100", "vencimento_desconto": _d(5)}).get_json()["proposta"]
    assert client.post(f"/api/ipva-propostas/{p['id']}/escolher", json={"opcao": "avista"}).status_code == 400
    assert client.post(f"/api/ipva-propostas/{p['id']}/escolher", json={"opcao": "parcelado"}).status_code == 400
    assert client.post(f"/api/ipva-propostas/{p['id']}/escolher", json={"opcao": "xyz"}).status_code == 400
    assert client.post(f"/api/ipva-propostas/{p['id']}/escolher", json={"opcao": "avista_desconto"}).status_code == 200


def test_nao_sobrescreve_ipva_existente(client):
    cid, vid, p = _proposta_salva(client)
    client.post("/api/ipva", json={"veiculo_id": vid, "ano_referencia": ANO, "valor": 999.0, "vencimento": _d(10)})
    assert _itens(client, cid)[0]["ipva_existente"] is True
    r = client.post(f"/api/ipva-propostas/{p['id']}/escolher", json={"opcao": "avista_desconto"})
    assert r.status_code == 400 and "já tem IPVA" in r.get_json()["erro"]
    ipvas = client.get(f"/api/veiculos/{vid}/ipva").get_json()
    assert len(ipvas) == 1 and ipvas[0]["valor"] == 999.0  # intacto


def test_desfazer_escolha(client):
    cid, vid, p = _proposta_salva(client)
    client.post(f"/api/ipva-propostas/{p['id']}/escolher", json={"opcao": "parcelado"})
    assert client.post(f"/api/ipva-propostas/{p['id']}/desfazer").status_code == 200
    assert client.get(f"/api/veiculos/{vid}/ipva").get_json() == []
    assert _itens(client, cid)[0]["proposta"]["opcao_escolhida"] == ""
    assert client.put(f"/api/veiculos/{vid}/ipva-proposta", json=_payload()).status_code == 200  # editável de novo


def test_desfazer_bloqueado_se_ja_pagou(client):
    cid, vid, p = _proposta_salva(client)
    client.post(f"/api/ipva-propostas/{p['id']}/escolher", json={"opcao": "avista_desconto"})
    iid = client.get(f"/api/veiculos/{vid}/ipva").get_json()[0]["id"]
    assert client.post(f"/api/ipva/{iid}/quitar").status_code == 200
    r = client.post(f"/api/ipva-propostas/{p['id']}/desfazer")
    assert r.status_code == 400
    assert len(client.get(f"/api/veiculos/{vid}/ipva").get_json()) == 1  # pagamento preservado


def test_ipva_excluido_em_outra_tela_libera_a_proposta(client):
    cid, vid, p = _proposta_salva(client)
    client.post(f"/api/ipva-propostas/{p['id']}/escolher", json={"opcao": "avista_desconto"})
    iid = client.get(f"/api/veiculos/{vid}/ipva").get_json()[0]["id"]
    assert client.delete(f"/api/ipva/{iid}").status_code == 200
    item = _itens(client, cid)[0]
    assert item["proposta"]["opcao_escolhida"] == "" and not item["ipva_existente"]


def test_excluir_veiculo_remove_proposta(client, app):
    cid, vid, p = _proposta_salva(client)
    assert client.delete(f"/api/veiculos/{vid}").status_code == 200
    from app import db
    from app.models.ipva_proposta import IpvaProposta
    with app.app_context():
        assert db.session.query(IpvaProposta).count() == 0


def test_pdf_com_opcao_proposta(client):
    cid, vid, p = _proposta_salva(client)
    r = client.get(f"/api/clientes/{cid}/relatorio?incluir=dados&incluir=proposta_ipva&ano={ANO}")
    assert r.status_code == 200 and r.data[:4] == b"%PDF"
    assert "proposta_ipva_" in r.headers["Content-Disposition"]
    # relatório normal continua igual (nome e conteúdo padrão)
    r2 = client.get(f"/api/clientes/{cid}/relatorio?incluir=dados&incluir=veiculos&incluir=ipva&incluir=licenciamento")
    assert r2.status_code == 200 and "relatorio_" in r2.headers["Content-Disposition"]
    # depois da escolha não há mais nada pendente para enviar
    client.post(f"/api/ipva-propostas/{p['id']}/escolher", json={"opcao": "avista"})
    r3 = client.get(f"/api/clientes/{cid}/relatorio?incluir=dados&incluir=proposta_ipva&ano={ANO}")
    assert r3.status_code == 404


def test_modal_do_pdf_tem_a_opcao(client):
    html = client.get("/clientes").get_data(as_text=True)
    assert 'id="pdf-proposta-ipva"' in html


def test_isolamento_entre_escritorios(app, client):
    from app import db
    from app.models.escritorio import Escritorio
    from app.services.auth_service import AuthService
    from app.services.configuracao_service import ConfiguracaoService

    cid, vid, p = _proposta_salva(client)
    with app.app_context():
        esc = Escritorio(nome="Escritório B", slug="escritorio-b")
        db.session.add(esc)
        db.session.commit()
        ConfiguracaoService(db.session, esc.id).seed_defaults()
        AuthService(db.session).seed_admin(esc.id)
    b = app.test_client()
    b.post("/e/escritorio-b/login", data={"nome_usuario": "admin", "senha": "admin123"})
    b.post("/trocar-senha", data={"nova_senha": "SenhaB12345", "confirmar_senha": "SenhaB12345"})

    assert b.get(f"/api/clientes/{cid}/ipva-propostas?ano={ANO}").status_code == 404
    assert b.put(f"/api/veiculos/{vid}/ipva-proposta", json=_payload()).status_code == 400
    assert b.post(f"/api/ipva-propostas/{p['id']}/escolher", json={"opcao": "avista"}).status_code == 400
    assert b.post(f"/api/ipva-propostas/{p['id']}/desfazer").status_code == 400
    assert b.put(f"/api/ipva-propostas/{p['id']}/vencimento", json={"vencimento": _d(9)}).status_code == 400
    assert b.get(f"/api/clientes/{cid}/relatorio?incluir=proposta_ipva&ano={ANO}").status_code == 404
    assert _itens(client, cid)[0]["proposta"]["opcao_escolhida"] == ""
