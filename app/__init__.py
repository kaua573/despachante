import os
import sqlite3
from flask import Flask, render_template, jsonify, request
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
from flask_login import LoginManager
from markupsafe import Markup
from sqlalchemy import event
from sqlalchemy.engine import Engine
from config import config

db = SQLAlchemy()
migrate = Migrate()
login_manager = LoginManager()


@event.listens_for(Engine, "connect")
def _ativar_wal_sqlite(dbapi_connection, connection_record):
    """
    Liga o modo WAL (Write-Ahead Logging) do SQLite em toda conexão nova.

    Isso ajuda em duas frentes: reduz bastante o erro "database is locked"
    quando mais de uma pessoa usa o sistema ao mesmo tempo (acesso pela rede
    local), e deixa leituras concorrentes (como o backup automático) mais
    seguras enquanto o banco está sendo escrito. Não tem efeito nenhum se o
    banco for PostgreSQL — o filtro isinstance abaixo garante isso.
    """
    if isinstance(dbapi_connection, sqlite3.Connection):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()


def create_app(config_name: str = "default") -> Flask:
    app = Flask(__name__, template_folder="templates", static_folder="static")
    app.config.from_object(config[config_name])
    config[config_name].init_app(app)

    db.init_app(app)
    migrate.init_app(app, db)

    # Flask-Login
    login_manager.init_app(app)
    login_manager.login_view = "auth.login"
    login_manager.login_message = None  # sem flash — o redirect já é suficiente

    @login_manager.user_loader
    def load_user(user_id: str):
        from app.models.usuario import Usuario
        return db.session.get(Usuario, int(user_id))

    if config_name == "production":
        # Atrás do proxy do Cloud Run: enxerga o IP e o https reais do visitante
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

    _registrar_escopo_tenant(app)
    _registrar_protecoes(app)

    _registrar_helpers_jinja(app)
    _registrar_blueprints(app)
    _registrar_handlers_erro(app)
    _registrar_favicon(app)
    _iniciar_backup_automatico(app)

    return app


def _registrar_protecoes(app: Flask) -> None:
    """Verificação de origem (anti-CSRF) e cabeçalhos de segurança em toda resposta."""
    from urllib.parse import urlparse

    @app.before_request
    def _checar_origem():
        # Todo navegador informa de que site partiu um POST/PUT/DELETE (Origin ou
        # Referer). Se informou e não é este mesmo site, recusa: é assim que um
        # site de terceiros tentaria agir em nome de quem está logado.
        if request.method in ("GET", "HEAD", "OPTIONS"):
            return None
        origem = request.headers.get("Origin") or request.headers.get("Referer")
        if not origem:
            return None  # clientes que não são navegadores (scripts, testes)
        hosts_aceitos = {request.host}
        encaminhado = request.headers.get("X-Forwarded-Host", "").split(",")[0].strip()
        if encaminhado:
            hosts_aceitos.add(encaminhado)
        if urlparse(origem).netloc not in hosts_aceitos:
            return jsonify({"ok": False, "erro": "Requisição recusada: origem não confiável."}), 403
        return None

    @app.after_request
    def _cabecalhos_seguranca(resp):
        h = resp.headers
        h.setdefault("X-Content-Type-Options", "nosniff")
        h.setdefault("X-Frame-Options", "SAMEORIGIN")
        h.setdefault("Referrer-Policy", "same-origin")
        h.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        h.setdefault("Content-Security-Policy",
                     "frame-ancestors 'self'; base-uri 'self'; form-action 'self'; object-src 'none'")
        if not app.debug and not app.testing:
            h.setdefault("Strict-Transport-Security", "max-age=31536000")
        if request.path.startswith("/api/"):
            h.setdefault("Cache-Control", "no-store")  # dados de clientes não ficam em cache
        # Páginas HTML e documentos enviados também têm dados de clientes: sem isso, o botão
        # "voltar" (ou um PC compartilhado) pode mostrar a página depois do logout.
        # Arquivos estáticos (CSS, JS, fontes, ícones) continuam com cache normal.
        if resp.mimetype == "text/html" or request.path.startswith("/static/uploads/documentos/"):
            h["Cache-Control"] = "no-store"
        return resp


def _registrar_helpers_jinja(app: Flask) -> None:
    def icon_svg(nome: str, classe: str = "icon") -> Markup:
        caminho = os.path.join(app.static_folder, "icons", f"{nome}.svg")
        if not os.path.exists(caminho):
            return Markup("")
        with open(caminho, "r", encoding="utf-8") as f:
            svg = f.read()
        import re
        if 'class="' in svg.split(">", 1)[0]:
            svg = re.sub(r'class="[^"]*"', f'class="{classe}"', svg, count=1)
        else:
            svg = svg.replace("<svg ", f'<svg class="{classe}" ', 1)

        # Fill da raiz (ex.: "#000000" dos ícones do SVG Repo) vira currentColor, para o
        # ícone herdar a cor do texto. Remover o atributo deixava o fill padrão (preto).
        svg = re.sub(r'(<svg[^>]*?\sfill=")(?!none")[^"]*(")', r'\1currentColor\2', svg, count=1)
        return Markup(svg)

    app.jinja_env.globals["icon"] = icon_svg

    from app.services.validacao_service import formatar_cpf, formatar_telefone, normalizar_placa

    app.jinja_env.filters["formatar_cpf"] = formatar_cpf
    app.jinja_env.filters["formatar_telefone"] = formatar_telefone

    def formatar_placa_exibicao(placa: str) -> str:
        return normalizar_placa(placa)

    app.jinja_env.filters["formatar_placa"] = formatar_placa_exibicao

    def fromjson(texto):
        """Usado na tela de log para tentar interpretar `detalhe` como JSON
        estruturado (antes/depois). Se não for JSON válido, retorna None e o
        template cai de volta para exibir o texto puro."""
        import json
        if not texto:
            return None
        try:
            return json.loads(texto)
        except (TypeError, ValueError):
            return None

    app.jinja_env.filters["fromjson"] = fromjson

    @app.context_processor
    def inject_tema():
        from flask import g
        from app.services.configuracao_service import ConfiguracaoService
        from app.services.base import escritorio_padrao_id
        from flask_login import current_user
        try:
            # Ordem de resolução: usuário logado > escritório já resolvido
            # nesta request pela rota de login por slug (g.escritorio_id
            # setado em auth.py antes de chamar render_template) > fallback
            # pro escritório "principal" (páginas sem usuário e sem slug,
            # como o seletor de escritório em /login).
            if current_user.is_authenticated:
                eid = current_user.escritorio_id
            elif getattr(g, "escritorio_id", None) is not None:
                eid = g.escritorio_id
            else:
                eid = escritorio_padrao_id(db.session)
            cfg = ConfiguracaoService(db.session, eid)
            modo = cfg.get("tema_modo", "claro")
            cor_chave = cfg.get("tema_cor", "azul")
            esc_nome = cfg.get("escritorio_nome", "")
            esc_logo = cfg.get("escritorio_logo", "")
        except Exception:
            modo, cor_chave, esc_nome, esc_logo = "claro", "azul", "", ""

        from app.services.configuracao_service import resolver_cor
        cor = resolver_cor(cor_chave)
        logo_url = ""
        if esc_logo:
            logo_url = f"/static/uploads/logo/{esc_logo}"
            try:
                caminho = os.path.join(app.config["LOGO_DIR"], esc_logo)
                logo_url += f"?v={int(os.path.getmtime(caminho))}"
            except OSError:
                pass
        return {
            "tema_modo": modo,
            "tema_cor_chave": cor_chave,
            "tema_cor": cor,
            "escritorio_nome": esc_nome,
            "escritorio_logo_url": logo_url,
        }


def aplicar_migracoes_leves(app: Flask) -> None:
    """
    Aplica migrações leves e idempotentes de schema (adicionar colunas que
    ainda não existem) diretamente via SQLite, sem depender do Flask-Migrate/
    Alembic estar configurado com `flask db init`.

    Motivo de existir: a instalação empacotada (.exe) não tem Python nem
    Flask CLI disponíveis na máquina do cliente, então `flask db upgrade`
    não é uma opção lá. Chamando esta função a cada start-up (logo após
    `db.create_all()`), a correção de schema vem embutida no próprio
    executável — o usuário só precisa instalar a versão nova por cima.

    Seguro de rodar repetidas vezes: cada bloco só altera a tabela se a
    coluna ainda não existir.
    """
    from sqlalchemy import inspect, text

    with app.app_context():
        inspector = inspect(db.engine)
        if "clientes" not in inspector.get_table_names():
            return  # instalação nova — create_all() já cria com o schema atual

        colunas = {c["name"] for c in inspector.get_columns("clientes")}

        with db.engine.begin() as conn:
            if "tipo_pessoa" not in colunas:
                conn.execute(text(
                    "ALTER TABLE clientes ADD COLUMN tipo_pessoa VARCHAR(2) NOT NULL DEFAULT 'PF'"
                ))
            if "cnpj" not in colunas:
                conn.execute(text("ALTER TABLE clientes ADD COLUMN cnpj VARCHAR(20)"))
                conn.execute(text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_clientes_cnpj ON clientes (cnpj)"
                ))

        if "log_acao" in inspector.get_table_names():
            colunas_log = {c["name"] for c in inspector.get_columns("log_acao")}
            with db.engine.begin() as conn:
                if "usuario_nome" not in colunas_log:
                    conn.execute(text("ALTER TABLE log_acao ADD COLUMN usuario_nome VARCHAR(100)"))
                if "hash_anterior" not in colunas_log:
                    conn.execute(text("ALTER TABLE log_acao ADD COLUMN hash_anterior VARCHAR(64)"))
                    conn.execute(text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS uq_log_acao_hash_anterior ON log_acao (hash_anterior)"
                    ))
                if "hash_atual" not in colunas_log:
                    conn.execute(text("ALTER TABLE log_acao ADD COLUMN hash_atual VARCHAR(64)"))
                    conn.execute(text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS uq_log_acao_hash_atual ON log_acao (hash_atual)"
                    ))

        _aplicar_migracao_multi_tenant(app, inspector)
        _migrar_unicidade_para_tenant(app)
        _garantir_indices(app)


# Índices nas colunas usadas para ligar tabelas e filtrar vencimentos. No
# PostgreSQL a chave estrangeira NÃO ganha índice sozinha: sem eles, cada tela
# varre a tabela inteira. IF NOT EXISTS torna seguro rodar a cada start.
_INDICES = [
    ("ix_veiculos_cliente_id", "veiculos", "cliente_id"),
    ("ix_ipva_veiculo_id", "ipva", "veiculo_id"),
    ("ix_ipva_pago_vencimento", "ipva", "pago, vencimento"),
    ("ix_ipva_parcela_ipva_id", "ipva_parcela", "ipva_id"),
    ("ix_licenciamento_veiculo_id", "licenciamento", "veiculo_id"),
    ("ix_licenciamento_pago_vencimento", "licenciamento", "pago, vencimento"),
    ("ix_multas_veiculo_id", "multas", "veiculo_id"),
    ("ix_multas_pago_vencimento", "multas", "pago, vencimento"),
    ("ix_documentos_cliente_id", "documentos", "cliente_id"),
    ("ix_contato_pendencia_cliente_id", "contato_pendencia", "cliente_id"),
    ("ix_contato_pendencia_veiculo_id", "contato_pendencia", "veiculo_id"),
    ("ix_log_acao_criado_em", "log_acao", "criado_em"),
]


def _garantir_indices(app: Flask) -> None:
    from sqlalchemy import inspect, text
    tabelas = set(inspect(db.engine).get_table_names())
    with db.engine.begin() as conn:
        for nome, tabela, colunas in _INDICES:
            if tabela in tabelas:
                conn.execute(text(f"CREATE INDEX IF NOT EXISTS {nome} ON {tabela} ({colunas})"))


def _aplicar_migracao_multi_tenant(app: Flask, inspector) -> None:
    """
    Introduz o suporte a múltiplos escritórios (tenants) em uma instalação
    que já existia como single-tenant.

    Estratégia: `db.create_all()` (chamado antes desta função) já criou a
    tabela `escritorios` nova, porque ela não existia. O que falta é: (1)
    garantir que existe um registro nela representando o escritório atual —
    quem já usava o sistema antes dessa mudança — e (2) adicionar a coluna
    `escritorio_id` em cada tabela que passou a exigi-la, preenchendo com o
    id desse escritório "herdado" nas linhas que já existiam.

    Sem isso, `escritorio_id NOT NULL` nos models quebraria toda leitura
    das linhas antigas, que não têm valor nenhum nessa coluna.

    As constraints únicas antigas (cpf/cnpj globais, nome_usuario global,
    hash do log global, regra de vencimento e placa globais) NÃO são tratadas
    aqui: no SQLite exigiriam reconstruir a tabela inteira. No PostgreSQL
    elas são trocadas pelas versões por escritório em
    `_migrar_unicidade_para_tenant()`, chamada logo depois desta função.
    """
    from sqlalchemy import text

    if "escritorios" not in inspector.get_table_names():
        return  # db.create_all() deveria ter criado — nada a fazer aqui

    with db.engine.begin() as conn:
        existe_algum = conn.execute(text("SELECT COUNT(*) FROM escritorios")).scalar()
        if existe_algum:
            escritorio_id = conn.execute(
                text("SELECT id FROM escritorios ORDER BY id LIMIT 1")
            ).scalar()
        else:
            # Instalação que já tinha dados antes do multi-tenant existir:
            # cria o escritório "herdado" que vai ser dono de tudo que já
            # existe. O nome/slug reais podem ser ajustados depois em
            # Configurações — o que importa aqui é o id existir.
            if db.engine.dialect.name == "postgresql":
                escritorio_id = conn.execute(text(
                    "INSERT INTO escritorios (slug, nome, ativo) "
                    "VALUES ('principal', 'Escritório principal', true) "
                    "RETURNING id"
                )).scalar()
            else:
                conn.execute(text(
                    "INSERT INTO escritorios (slug, nome, ativo) "
                    "VALUES ('principal', 'Escritório principal', 1)"
                ))
                escritorio_id = conn.execute(text("SELECT last_insert_rowid()")).scalar()

    tabelas_para_migrar = {
        "usuarios": "INTEGER",
        "clientes": "INTEGER",
        "veiculos": "INTEGER",
        "regra_vencimento": "INTEGER",
        "templates_relatorio": "INTEGER",
        "log_acao": "INTEGER",
    }

    for tabela, tipo_coluna in tabelas_para_migrar.items():
        if tabela not in inspector.get_table_names():
            continue
        colunas = {c["name"] for c in inspector.get_columns(tabela)}
        if "escritorio_id" in colunas:
            continue
        with db.engine.begin() as conn:
            conn.execute(text(f"ALTER TABLE {tabela} ADD COLUMN escritorio_id {tipo_coluna}"))
            conn.execute(
                text(f"UPDATE {tabela} SET escritorio_id = :eid WHERE escritorio_id IS NULL"),
                {"eid": escritorio_id},
            )
        app.logger.info(f"[multi-tenant] escritorio_id adicionado e preenchido em '{tabela}'")

    # `configuracoes` é especial: a chave primária deixa de ser só `chave` e
    # passa a ser composta (escritorio_id, chave). Mudar a PK de uma tabela
    # existente não dá pra fazer com ALTER TABLE ADD COLUMN simples em
    # nenhum dos dois bancos — mas como o volume de linhas é pequeno
    # (algumas dezenas de chaves de config), reconstruir a tabela aqui é
    # seguro e rápido.
    if "configuracoes" in inspector.get_table_names():
        colunas_config = {c["name"] for c in inspector.get_columns("configuracoes")}
        if "escritorio_id" not in colunas_config:
            with db.engine.begin() as conn:
                conn.execute(text(
                    "CREATE TABLE configuracoes_novo ("
                    "escritorio_id INTEGER NOT NULL, "
                    "chave VARCHAR(100) NOT NULL, "
                    "valor TEXT, "
                    "PRIMARY KEY (escritorio_id, chave))"
                ))
                conn.execute(
                    text(
                        "INSERT INTO configuracoes_novo (escritorio_id, chave, valor) "
                        "SELECT :eid, chave, valor FROM configuracoes"
                    ),
                    {"eid": escritorio_id},
                )
                conn.execute(text("DROP TABLE configuracoes"))
                conn.execute(text("ALTER TABLE configuracoes_novo RENAME TO configuracoes"))
            app.logger.info("[multi-tenant] tabela 'configuracoes' migrada para chave composta")


# (tabela, colunas da constraint GLOBAL antiga, nome da nova, colunas da nova)
_UNICIDADE_POR_TENANT = [
    ("usuarios", ("nome_usuario",),
     "uq_usuarios_escritorio_nome", ("escritorio_id", "nome_usuario")),
    ("clientes", ("cpf",),
     "uq_clientes_escritorio_cpf", ("escritorio_id", "cpf")),
    ("clientes", ("cnpj",),
     "uq_clientes_escritorio_cnpj", ("escritorio_id", "cnpj")),
    ("log_acao", ("hash_anterior",),
     "uq_log_acao_escritorio_hash_anterior", ("escritorio_id", "hash_anterior")),
    ("log_acao", ("hash_atual",),
     "uq_log_acao_escritorio_hash_atual", ("escritorio_id", "hash_atual")),
    ("regra_vencimento", ("final_placa", "especie"),
     "uq_regra_escritorio_final_especie", ("escritorio_id", "final_placa", "especie")),
]


def _migrar_unicidade_para_tenant(app: Flask) -> None:
    """
    PostgreSQL: troca as constraints únicas GLOBAIS (anteriores ao multi-tenant)
    pelas versões por escritório que os models já declaram.

    Sem isso, `create_all()` não altera tabelas existentes, então o banco
    continua com `UNIQUE (nome_usuario)` e afins: o segundo escritório não
    consegue nascer (o `admin` inicial colide com o do primeiro), nem ter o
    mesmo CPF de cliente, a mesma placa, etc.

    As constraints antigas são localizadas pelas COLUNAS, não pelo nome
    (o Postgres gera nomes como `usuarios_nome_usuario_key` automaticamente,
    e o nome varia conforme o banco tenha sido criado por create_all ou
    migrado de outro lugar). Idempotente e protegida por advisory lock, pois
    várias instâncias/workers podem subir ao mesmo tempo. Tudo roda em uma
    única transação: ou troca tudo, ou nada.

    No SQLite não faz nada (não dá pra dropar constraint inline sem
    reconstruir a tabela, e a instalação desktop é de um escritório só).
    """
    from sqlalchemy import inspect, text

    if db.engine.dialect.name != "postgresql":
        return

    with db.engine.begin() as conn:
        # Lock de transação: libera sozinho no commit/rollback.
        conn.execute(text("SELECT pg_advisory_xact_lock(740301)"))
        insp = inspect(conn)
        tabelas = set(insp.get_table_names())

        for tabela, antigas, nome_novo, novas in _UNICIDADE_POR_TENANT:
            if tabela not in tabelas:
                continue
            colunas = {c["name"] for c in insp.get_columns(tabela)}
            if not set(novas) <= colunas:
                continue  # escritorio_id ainda não existe — nada a fazer

            constraints = insp.get_unique_constraints(tabela)

            for uc in constraints:
                if tuple(uc["column_names"]) == antigas:
                    conn.execute(text(
                        f'ALTER TABLE "{tabela}" DROP CONSTRAINT IF EXISTS "{uc["name"]}"'
                    ))
                    app.logger.info(f"[multi-tenant] removida constraint global {uc['name']}")

            # Índices únicos "soltos" (ex.: criados por CREATE UNIQUE INDEX em
            # migrações antigas). Os que só sustentam uma constraint já foram
            # tratados acima; os parciais (WHERE) são intencionais, não mexe.
            for ix in insp.get_indexes(tabela):
                parcial = (ix.get("dialect_options") or {}).get("postgresql_where")
                if (ix.get("unique") and not ix.get("duplicates_constraint")
                        and not parcial and tuple(ix["column_names"]) == antigas):
                    conn.execute(text(f'DROP INDEX IF EXISTS "{ix["name"]}"'))
                    app.logger.info(f"[multi-tenant] removido índice único global {ix['name']}")

            if nome_novo not in {uc["name"] for uc in constraints}:
                cols = ", ".join(f'"{c}"' for c in novas)
                conn.execute(text(
                    f'ALTER TABLE "{tabela}" ADD CONSTRAINT "{nome_novo}" UNIQUE ({cols})'
                ))
                app.logger.info(f"[multi-tenant] criada constraint {nome_novo}")

        # Placa de veículo: índice único parcial (só veículos não vendidos).
        # No Postgres o índice antigo era global e SEM o WHERE; recria por
        # escritório e com o filtro, como o model declara.
        if "veiculos" in tabelas:
            colunas_v = {c["name"] for c in insp.get_columns("veiculos")}
            if {"escritorio_id", "placa", "situacao"} <= colunas_v:
                atual = next(
                    (ix for ix in insp.get_indexes("veiculos")
                     if ix["name"] == "uq_veiculo_placa_ativo"),
                    None,
                )
                if atual is None or tuple(atual["column_names"]) != ("escritorio_id", "placa"):
                    conn.execute(text('DROP INDEX IF EXISTS "uq_veiculo_placa_ativo"'))
                    conn.execute(text(
                        'CREATE UNIQUE INDEX "uq_veiculo_placa_ativo" '
                        'ON "veiculos" ("escritorio_id", "placa") '
                        "WHERE situacao != 'vendido'"
                    ))
                    app.logger.info("[multi-tenant] índice uq_veiculo_placa_ativo recriado por escritório")


def _registrar_blueprints(app: Flask) -> None:
    from app.routes.main import bp as main_bp
    from app.routes.clientes import bp as clientes_bp
    from app.routes.veiculos import bp as veiculos_bp
    from app.routes.veiculos_geral import bp as veiculos_geral_bp
    from app.routes.painel import bp as painel_bp
    from app.routes.configuracoes import bp as config_bp
    from app.routes.relatorios import bp as relatorios_bp
    from app.routes.ipva import bp as ipva_bp
    from app.routes.ipva_proposta import bp as ipva_proposta_bp
    from app.routes.pendencias import bp as pendencias_bp
    from app.routes.auth import bp as auth_bp
    from app.routes.admin import bp as admin_bp
    from app.routes.super_admin import bp as super_admin_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(super_admin_bp)
    app.register_blueprint(main_bp)
    app.register_blueprint(clientes_bp)
    app.register_blueprint(veiculos_bp)
    app.register_blueprint(veiculos_geral_bp)
    app.register_blueprint(painel_bp)
    app.register_blueprint(config_bp)
    app.register_blueprint(relatorios_bp)
    app.register_blueprint(ipva_bp)
    app.register_blueprint(ipva_proposta_bp)
    app.register_blueprint(pendencias_bp)


def _registrar_favicon(app: Flask) -> None:
    @app.route("/favicon.ico")
    def favicon():
        from flask import redirect, Response
        from app.services.configuracao_service import ConfiguracaoService
        from app.services.base import escritorio_padrao_id
        try:
            logo = ConfiguracaoService(db.session, escritorio_padrao_id(db.session)).get("escritorio_logo", "")
        except Exception:
            logo = ""
        if not logo:
            return Response(status=204)
        return redirect(f"/static/uploads/logo/{logo}", code=302)


def _registrar_escopo_tenant(app: Flask) -> None:
    """
    Fixa `g.escritorio_id` uma vez por request, a partir do usuário logado.
    Todo service que lida com dado de escritório usa esse valor — nenhuma
    rota resolve "de qual escritório é isso" por conta própria, evitando
    que cada uma decida (ou esqueça de decidir) isso do seu próprio jeito.

    Fica `None` em rotas sem usuário logado (ex.: a própria tela de login) —
    por ora essas rotas não tocam dado de escritório nenhum, então não tem
    problema. Se isso mudar, o valor `None` já faz `TenantService.scoped()`
    estourar erro na hora, em vez de vazar dado silenciosamente.
    """
    from flask import g
    from flask_login import current_user

    @app.before_request
    def _definir_escritorio_atual():
        g.escritorio_id = current_user.escritorio_id if current_user.is_authenticated else None


def _registrar_handlers_erro(app: Flask) -> None:
    @app.errorhandler(403)
    def acesso_negado(e):
        return render_template("errors/403.html"), 403


def _iniciar_backup_automatico(app: Flask) -> None:
    import threading

    if os.environ.get("WERKZEUG_RUN_MAIN") != "true" and app.debug:
        return

    from app.services.backup_service import BackupService

    def _loop():
        import time
        from app.services.configuracao_service import ConfiguracaoService

        evento = BackupService.evento_reagendamento

        while True:
            with app.app_context():
                try:
                    from app.services.base import escritorio_padrao_id
                    # O backup é do banco inteiro (todos os escritórios), então
                    # o intervalo configurado não é por tenant de verdade — lê
                    # do escritório "principal" como configuração efetivamente
                    # global do sistema.
                    minutos = int(ConfiguracaoService(db.session, escritorio_padrao_id(db.session)).get("backup_intervalo_min", "30"))
                except Exception:
                    minutos = 30

            segundos = max(60, minutos * 60)
            evento.wait(timeout=segundos)
            evento.clear()

            with app.app_context():
                try:
                    BackupService(app.config["BACKUP_DIR"]).fazer_backup()
                except Exception as e:
                    app.logger.error(f"[backup] Erro no backup automático: {e}")

    t = threading.Thread(target=_loop, daemon=True, name="backup-auto")
    t.start()
