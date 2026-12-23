"""Real configuration files as vault values: the password shows nowhere and what stands beside it stays usable."""
from __future__ import annotations

import base64
import time

import pytest

from turbo_memory_mcp.world.secret_guard import mask, masked_answer, secret_parts

FILES: dict[str, tuple[str, str]] = {
    # name: (file text with the placeholder @@ where the password stands, harmless words of the file separated by spaces)
    # --- INI ---
    "my_cnf": (
        """\
[client]
host = mysql.acme.internal
port = 3306
user = shop_app
password = @@

[mysqldump]
quick
max_allowed_packet = 64M
""",
        "mysql.acme.internal 3306 shop_app",
    ),
    "php_ini": (
        """\
[PHP]
memory_limit = 256M
error_log = /var/log/php/error.log

[MySQLi]
mysqli.default_port = 3306
mysqli.default_host = "mysql.acme.internal"
mysqli.default_user = "webshop"
mysqli.default_pw = "@@"
""",
        "/var/log/php/error.log 3306 mysql.acme.internal webshop",
    ),
    "php_fpm_pool": (
        """\
[www]
user = www-data
group = www-data
listen = /run/php/php-fpm.sock
pm = dynamic
pm.max_children = 20
env[DB_HOST] = db.acme.internal
env[DB_USER] = webshop
env[DB_PASSWORD] = @@
""",
        "www-data /run/php/php-fpm.sock db.acme.internal webshop",
    ),
    "odbc_ini": (
        """\
[ODBC Data Sources]
Warehouse = PostgreSQL Unicode

[Warehouse]
Driver = /usr/lib/odbc/psqlodbcw.so
Servername = warehouse.acme.internal
Port = 5432
Database = sales
UserName = report_reader
Password = @@
""",
        "/usr/lib/odbc/psqlodbcw.so warehouse.acme.internal 5432 sales report_reader",
    ),
    "pypirc": (
        """\
[distutils]
index-servers =
    internal

[internal]
repository = https://pypi.acme.internal/legacy/
username = ci-publisher
password = @@
""",
        "https://pypi.acme.internal/legacy/ pypi.acme.internal ci-publisher",
    ),
    "npmrc": (
        """\
registry=https://npm.acme.internal/
//npm.acme.internal/:username=ci-publisher
//npm.acme.internal/:_password=@@
//npm.acme.internal/:email=ci@acme.internal
""",
        "https://npm.acme.internal/ npm.acme.internal ci-publisher ci@acme.internal",
    ),
    "alembic_ini": (
        """\
[alembic]
script_location = migrations
sqlalchemy.url = postgresql+psycopg://ledger_owner:@@@db.acme.internal:5432/ledger

[logger_alembic]
level = INFO
handlers = console
qualname = alembic
""",
        "migrations ledger_owner db.acme.internal 5432",
    ),
    "setup_cfg": (
        """\
[metadata]
name = invoice-tools
version = 1.4.0

[deploy]
host = deploy.acme.internal
user = releaser
password = @@
target = /srv/invoice-tools
""",
        "invoice-tools deploy.acme.internal releaser /srv/invoice-tools",
    ),
    "supervisord_conf": (
        """\
[supervisord]
logfile=/var/log/supervisor/supervisord.log

[inet_http_server]
port=127.0.0.1:9001
username=operator
password=@@

[program:worker]
command=/srv/app/bin/worker
""",
        "/var/log/supervisor/supervisord.log 127.0.0.1 9001 operator /srv/app/bin/worker",
    ),
    "ini_colon_without_space": (
        """\
[db]
host:db.acme.internal
port:5432
name:inventory
user:stock_app
password:@@
""",
        "db.acme.internal 5432 inventory stock_app",
    ),
    "ini_value_on_next_line": (
        """\
[database]
host = db.acme.internal
port = 5432
password =
    @@
user = booking_app
name = bookings
""",
        "db.acme.internal 5432 booking_app bookings",
    ),
    "ini_passwords_section": (
        """\
[hosts]
db = db.acme.internal
cache = redis.acme.internal

[users]
db = crm_app

[passwords]
db = @@
""",
        "db.acme.internal redis.acme.internal crm_app",
    ),
    # --- .properties ---
    "spring_properties": (
        """\
server.port=8080
spring.datasource.url=jdbc:postgresql://db.acme.internal:5432/orders
spring.datasource.username=orders_app
spring.datasource.password=@@
spring.jpa.hibernate.ddl-auto=validate
""",
        "8080 db.acme.internal 5432 orders_app",
    ),
    "properties_colon": (
        """\
# connection of the nightly import
db.host:db.acme.internal
db.port:5432
db.name:catalog
db.user:import_job
db.password:@@
""",
        "db.acme.internal 5432 catalog import_job",
    ),
    "log4j_properties": (
        """\
log4j.rootLogger=INFO, DB
log4j.appender.DB=org.apache.log4j.jdbc.JDBCAppender
log4j.appender.DB.driver=org.postgresql.Driver
log4j.appender.DB.URL=jdbc:postgresql://logs.acme.internal:5432/audit
log4j.appender.DB.user=log_writer
log4j.appender.DB.password=@@
log4j.appender.DB.layout=org.apache.log4j.PatternLayout
""",
        "logs.acme.internal 5432 log_writer org.postgresql.Driver",
    ),
    # --- YAML ---
    "compose_environment_map": (
        """\
services:
  db:
    image: postgres:16
    ports:
      - "5432:5432"
    environment:
      POSTGRES_USER: shop_app
      POSTGRES_DB: webshop
      POSTGRES_PASSWORD: @@
    volumes:
      - pgdata:/var/lib/postgresql/data
""",
        "postgres:16 5432 shop_app webshop /var/lib/postgresql/data",
    ),
    "compose_environment_list": (
        """\
services:
  api:
    image: registry.acme.internal/api:2.3
    environment:
      - DB_HOST=db.acme.internal
      - DB_USER=shop_app
      - DB_PASSWORD=@@
      - DB_NAME=webshop
    ports:
      - "8080:8080"
""",
        "registry.acme.internal db.acme.internal shop_app webshop 8080",
    ),
    "kubernetes_secret": (
        """\
apiVersion: v1
kind: Secret
metadata:
  name: billing-db
  namespace: finance
type: Opaque
stringData:
  host: db.acme.internal
  username: billing_app
  password: "@@"
""",
        "billing-db finance db.acme.internal billing_app",
    ),
    "kubernetes_deployment_env": (
        """\
spec:
  containers:
    - name: api
      image: registry.acme.internal/api:2.3
      env:
        - name: DB_HOST
          value: db.acme.internal
        - name: DB_USER
          value: shop_app
        - name: DB_PASSWORD
          value: @@
""",
        "registry.acme.internal db.acme.internal shop_app",
    ),
    "kubernetes_configmap_json_block": (
        """\
apiVersion: v1
kind: ConfigMap
metadata:
  name: reports-config
data:
  config.json: |
    {
      "host": "db.acme.internal",
      "user": "report_reader",
      "password": "@@"
    }
""",
        "reports-config db.acme.internal report_reader",
    ),
    "helm_values": (
        """\
replicaCount: 2
image:
  repository: registry.acme.internal/crm
  tag: "4.1"
postgresql:
  auth:
    username: crm_app
    password: @@
    database: customers
ingress:
  host: crm.acme.internal
""",
        "registry.acme.internal/crm crm_app customers crm.acme.internal",
    ),
    "ansible_vars": (
        """\
---
ansible_user: deployer
ansible_host: app01.acme.internal
ansible_become_password: "@@"
app_root: /srv/webshop
app_port: 8080
""",
        "deployer app01.acme.internal /srv/webshop 8080",
    ),
    "gitlab_ci_variables": (
        """\
variables:
  POSTGRES_HOST: postgres.acme.internal
  POSTGRES_DB: integration
  POSTGRES_USER: ci_runner
  POSTGRES_PASSWORD: "@@"

test:
  image: python:3.12
  script:
    - pytest tests/integration
""",
        "postgres.acme.internal integration ci_runner python:3.12",
    ),
    "spring_application_yml": (
        """\
server:
  port: 8080
spring:
  datasource:
    url: jdbc:postgresql://db.acme.internal:5432/orders
    username: orders_app
    password: @@
  jpa:
    hibernate:
      ddl-auto: validate
""",
        "8080 db.acme.internal 5432 orders_app",
    ),
    "rails_database_yml": (
        """\
default: &default
  adapter: postgresql
  pool: 5

production:
  <<: *default
  host: db.acme.internal
  database: storefront_production
  username: storefront
  password: @@
""",
        "postgresql db.acme.internal storefront_production storefront",
    ),
    "prometheus_basic_auth": (
        """\
scrape_configs:
  - job_name: node-exporter
    metrics_path: /metrics
    basic_auth:
      username: prometheus
      password: @@
    static_configs:
      - targets: ["node01.acme.internal:9100"]
""",
        "node-exporter /metrics prometheus node01.acme.internal 9100",
    ),
    "grafana_provisioning_yaml": (
        """\
apiVersion: 1
datasources:
  - name: Warehouse
    type: postgres
    url: warehouse.acme.internal:5432
    user: grafana_reader
    jsonData:
      database: sales
    secureJsonData:
      password: "@@"
""",
        "Warehouse warehouse.acme.internal 5432 grafana_reader sales",
    ),
    "yaml_multi_document": (
        """\
apiVersion: v1
kind: ConfigMap
metadata: {name: billing-config}
data:
  DB_HOST: db.acme.internal
---
apiVersion: v1
kind: Secret
metadata: {name: billing-db}
stringData:
  DB_USER: billing_app
  DB_PASSWORD: "@@"
""",
        "billing-config db.acme.internal billing-db billing_app",
    ),
    # --- JSON ---
    "appsettings_json": (
        """\
{
  "Logging": {"LogLevel": {"Default": "Information"}},
  "AllowedHosts": "orders.acme.internal",
  "ConnectionStrings": {
    "Default": "Server=sql01.acme.internal,1433;Database=Orders;User Id=orders_app;Password=@@"
  }
}
""",
        "orders.acme.internal sql01.acme.internal 1433 Orders orders_app",
    ),
    "aws_secrets_manager_json": (
        """\
{
  "engine": "postgres",
  "host": "billing.cluster.eu-west-1.rds.amazonaws.com",
  "port": 5432,
  "username": "billing_app",
  "password": "@@",
  "dbname": "invoices",
  "dbInstanceIdentifier": "billing-primary"
}
""",
        "postgres billing.cluster.eu-west-1.rds.amazonaws.com 5432 billing_app invoices billing-primary",
    ),
    "ecs_task_definition": (
        """\
{
  "family": "orders-api",
  "containerDefinitions": [{
    "name": "api",
    "image": "registry.acme.internal/orders:1.8",
    "environment": [
      {"name": "DB_HOST", "value": "db.acme.internal"},
      {"name": "DB_USER", "value": "orders_app"},
      {"name": "DB_PASSWORD", "value": "@@"}
    ]
  }]
}
""",
        "orders-api registry.acme.internal/orders:1.8 db.acme.internal orders_app",
    ),
    "package_config_auth": (
        """\
{
  "name": "storefront-ui",
  "version": "3.2.0",
  "registry": "https://npm.acme.internal/",
  "auth": {
    "username": "ci-publisher",
    "password": "@@"
  }
}
""",
        "storefront-ui 3.2.0 https://npm.acme.internal/ ci-publisher",
    ),
    "terraform_tfvars_json": (
        """\
{
  "region": "eu-central-1",
  "instance_class": "db.t3.medium",
  "db_name": "inventory",
  "db_username": "stock_admin",
  "db_password": "@@",
  "db_port": 5432
}
""",
        "eu-central-1 db.t3.medium inventory stock_admin 5432",
    ),
    "grafana_datasource_json": (
        """\
{
  "name": "Warehouse",
  "type": "postgres",
  "access": "proxy",
  "url": "warehouse.acme.internal:5432",
  "user": "grafana_reader",
  "jsonData": {"database": "sales", "sslmode": "require"},
  "secureJsonData": {"password": "@@"}
}
""",
        "Warehouse warehouse.acme.internal 5432 grafana_reader sales",
    ),
    "json_with_comments": (
        """\
{
  // connection used by the local tools
  "host": "db.acme.internal",
  "port": 5432,
  "user": "dev_tools",
  "password": "@@", // rotated every quarter
  "schemas": [
    "public",
    "reporting",
  ],
}
""",
        "db.acme.internal 5432 dev_tools public reporting",
    ),
    # --- TOML ---
    "cargo_credentials": (
        """\
[registry]
default = "acme-crates"

[registries.acme-crates]
index = "sparse+https://crates.acme.internal/index/"
token = "@@"
""",
        "acme-crates crates.acme.internal",
    ),
    "toml_database_table": (
        """\
title = "booking service"

[server]
listen = "0.0.0.0:8080"

[database]
host = "db.acme.internal"
port = 5432
user = "booking_app"
password = "@@"
name = "bookings"
""",
        "0.0.0.0:8080 db.acme.internal 5432 booking_app bookings",
    ),
    "toml_passwords_table": (
        """\
[hosts]
primary = "db.acme.internal"
replica = "db-replica.acme.internal"

[users]
primary = "crm_app"

[passwords]
primary = "@@"
""",
        "db.acme.internal db-replica.acme.internal crm_app",
    ),
    "toml_inline_table": (
        """\
[service]
name = "mailer"
workers = 4
smtp = { host = "smtp.acme.internal", port = 587, user = "notifier", password = "@@" }
spool = "/var/spool/mailer"
""",
        "mailer smtp.acme.internal 587 notifier /var/spool/mailer",
    ),
    "toml_triple_quoted": (
        '''\
[database]
host = "db.acme.internal"
port = 5432
user = "archive_app"
password = """@@"""
path = "/srv/archive"
''',
        "db.acme.internal 5432 archive_app /srv/archive",
    ),
}

@pytest.mark.parametrize("password", ["Summer2024", "48291305", "Kq7xmR91pLwT4z"])
@pytest.mark.parametrize("name", FILES)
def test_the_password_of_a_real_file_is_masked(name: str, password: str) -> None:
    text, beside = FILES[name]
    value = text.replace("@@", password)
    secrets = [value, *secret_parts(value, declared=True)]
    assert mask(f"login {password} failed", secrets) == "login *** failed"
    assert mask(beside, secrets) == beside


# Vault values from which a password once showed, and the password.
KEY_LINE = "Kc8Rk2vTq9XbLw3ZpYt7Hs5Nd1Mf6GjA"


def _encoded(text: str, width: int = 0) -> str:
    whole = base64.b64encode(text.encode()).decode()
    return "\n".join(f"    {whole[at:at + width]}" for at in range(0, len(whole), width)) if width else whole


REPORTED = [
    ("[passwords]\nWiFi - guest = Summer2024\n", "Summer2024"),
    ("[passwords]\nadmin --old = Summer2024\n", "Summer2024"),
    ("DB password - prod = Summer2024\nport = 5432\n", "Summer2024"),
    ("MYSQLPW=Summer2024\n", "Summer2024"),
    ('{"pW": "Summer2024"}', "Summer2024"),
    ("kind: Secret\ndata:\n  application.yml: >-\n" + _encoded("db:\n  password: Summer2024\n# " + "x " * 60, 76) + "\n", "Summer2024"),
    ("[passwords]\nadmin = Summer2024 ; main db\n", "Summer2024"),
    ('[passwords]\nadmin = "Summer2024" # main db\n', "Summer2024"),
    ("\ufeff[passwords]\nadmin = Summer2024\n", "Summer2024"),
    ("[database]\nuser = billing\npassword = Summer%%2024\nname = orders\n", "Summer%2024"),
    ("[alembic]\nsqlalchemy.url = postgresql://billing:Summer%%262024@db.example.com/orders\n", "Summer&2024"),
    ("[Service]\nEnvironment=DB_PASSWORD=Summer%%2024\n", "Summer%2024"),
    ('DB_USER="ACME\\billing"\nDB_PASSWORD="ab\\fcd12"\n', "ab\\fcd12"),
    ('{"validator_password": {"sensitive": true, "value": "Summer2024"}}', "Summer2024"),
    (f"kind: Secret\ndata:\n  tls.key: {_encoded(f'-----BEGIN PRIVATE KEY-----{chr(10)}{KEY_LINE}{chr(10)}-----END PRIVATE KEY-----')}\n", KEY_LINE),
    (f'{{"auths": {{"ghcr.io": {{"auth": "{_encoded("octocat:vR8tQz3LmX2pWn6KdY4s")}"}}}}}}', "vR8tQz3LmX2pWn6KdY4s"),
    ("data:\n  application.yml: |\n" + _encoded("spring:\n  datasource:\n    username: shop\n    password: Summer2024\n# " + "x " * 40, 76) + "\n", "Summer2024"),
    ("platform_passwords:\n  db: Summer2024\n", "Summer2024"),
    ("config_passwords:\n  db: Summer2024\n", "Summer2024"),
    ('{"platformPasswords": ["Summer2024"]}', "Summer2024"),
    ("[platform_passwords]\ndb = Summer2024\n", "Summer2024"),
    ('{"dbPw": "Summer2024"}', "Summer2024"),
    ("DB_PW=Summer2024\n", "Summer2024"),
    ("db.password=\\\r\n    Summer2024\r\ndb.port=5432\r\n", "Summer2024"),
    ('{"name": "database login", "key": "DB_PASSWORD", "value": "Summer2024"}', "Summer2024"),
    ('[{"ParameterKey": "DBPassword", "ParameterValue": "Summer2024"}]', "Summer2024"),
    ("password_db: /Summer2024\n", "/Summer2024"),
    ('{"db_password_prod": {"sensitive": true, "type": "string", "value": "Summer2024"}}', 'Summer2024'),
    ('{"password2": {"value": "Summer2024"}}', 'Summer2024'),
    ('passwords_prod:\n  db: Summer2024\n', 'Summer2024'),
    ('[passwords_prod]\ndb = "Summer2024"\n', 'Summer2024'),
    ('[passwords]\nadmin = Summer2024\n', 'Summer2024'),
    ('[db]\npassword:Summer2024\nport:5432\n', 'Summer2024'),
    ('[db]\npassword:Kq7x}m{91&pL;wT\n', 'Kq7x}m{91&pL;wT'),
    ('[www]\nenv[DB_PASSWORD] = Summer2024\n', 'Summer2024'),
    ('[MySQLi]\nmysqli.default_pw = "Summer2024"\n', 'Summer2024'),
    ('pw: Summer2024\n', 'Summer2024'),
    ('[mail]\npassword =\n    Summer2024\nserver = smtp.example.com\n', 'Summer2024'),
    ('db.password=two words \\\n   7\n', 'two words 7'),
    ('env:\n  - name: DB_PASSWORD\n    value: Summer2024\n', 'Summer2024'),
    ('{"environment":[{"name":"DB_PASSWORD","value":"Summer2024"}]}', 'Summer2024'),
    ('data:\n  password: U3VtbWVyMjAyNA==\n', 'Summer2024'),
    ('<add name="D" connectionString="Server=db;User Id=b;Password=Summer&amp;2024;" providerName="x" />', 'Summer&2024'),
    ('<add connectionString="Server=db;User Id=b;Password=&quot;Summer2024&quot;;Database=orders" />', 'Summer2024'),
    ('<add connectionString="Server=db;Password=&quot;Kq7x}m{91&amp;pL;wT&quot;;" />', 'Kq7x}m{91&pL;wT'),
    ('<add key="AdminPassword" value="Summer2024"/>', 'Summer2024'),
    ('docker run -e "DB_PASSWORD=Summer&x=2024" -e "DB_NAME=orders" pg', 'Summer&x=2024'),
    ("docker run --env=DB_PASSWORD='A=Summer2024' --network=b r", 'A=Summer2024'),
    ('Environment="DB_PASSWORD=Summer%%2024"', 'Summer%2024'),
    ('allow = "10.0.0.1 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 10.0.0.2 "\n[passwords]\ndb = "Summer2024"\n', 'Summer2024'),
    ('passwords:\n  db: /Summer2024\n', '/Summer2024'),
]


@pytest.mark.parametrize(("value", "password"), REPORTED)
@pytest.mark.parametrize("declared", [True, False])
def test_a_reported_leak_stays_closed(value: str, password: str, declared: bool) -> None:
    assert mask(f"login {password} failed", [value, *secret_parts(value, declared=declared)]) == "login *** failed"


# Vault values of which harmless words were once hidden, and those words.
HARMLESS = [
    ('<add name="Default" connectionString="Data Source=SQL01\\SQLEXPRESS;User ID=billing;Password=Summer2024" />', "SQL01\\SQLEXPRESS"),
    ('DB_SERVER="SQL01\\SQLEXPRESS"\nDB_USER="ACME\\billing"\nDB_PASSWORD="Summer2024"\n', "SQL01\\SQLEXPRESS ACME\\billing"),
    ("Server=SQL02\\UAT2019;Password=Summer2024", "SQL02\\UAT2019"),
    ("mssql+pyodbc://billing:Summer2024@db.example.com/orders?driver=ODBC+Driver+18+for+SQL+Server", "[ODBC Driver 18 for SQL Server]"),
    ("postgresql://b:Summer2024@db.example.com/orders?application_name=order+service", "order service"),
    ('DISCOUNT="50%% off"\n', "50% off"),
    ("SECRETS_DIR=/run/secrets\nDB_USER=billing\nDB_PASSWORD=Summer2024\n", "/run/secrets/db_password"),
    ("DB_PASSWORD_FILE=/run/db_password\n", "/run/db_password"),
    ("secrets:\n  db_password:\n    file: ./secrets/db_password\n", "./secrets/db_password"),
    ('PASSWORD_POLICY={"charset":"utf8mb4","mode":"strict"}\n', "utf8mb4 strict"),
    ("DB_PASSWORD=Summer2024\nkubectl create secret generic ledger --namespace=production\n", "production"),
    ("secrets_dir: /run/secrets\n", "/run/secrets"),
    ("password_file: /etc/shadow\n", "/etc/shadow"),
    ('{"passwordFile": "/secrets/pw"}', "/secrets/pw"),
    ("secret_path: /secrets\n", "/secrets"),
    ("passwordRules:\n  charset: utf8mb4\n", "utf8mb4"),
    ("db_password_reset_form:\n  charset: utf8mb4\n", "utf8mb4"),
    ('{"dependencies": {"react": "^18.2.0"}, "engines": {"node": ">=20.11.0"}}', 'react ^18.2.0 node >=20.11.0'),
    ('uses: actions/checkout@v4\nwith: docker/login-action@v3\n', 'actions/checkout@v4 docker/login-action@v3'),
    ('requires-python = ">=3.11"\n', '>=3.11'),
    ('DBPassword:\n    Type: String\n', 'Type: String'),
    ('smtp://info%40example.com:Summer2024@smtp.example.com:587', 'info@example.com smtp.example.com'),
    ('postgresql://b:Summer2024@db.example.com/orders?application_name=order%20service&sslrootcert=%2Fetc%2Fssl%2Fca.pem', 'order service /etc/ssl/ca.pem'),
    ('Endpoint=sb://ledger.servicebus.windows.net/;SharedAccessKeyName=RootManageSharedAccessKey;SharedAccessKey=q83vEjRWeJq83vEjRWeJq83vEjRWeJq83vEjRWeJq80=', 'RootManageSharedAccessKey'),
    ('mongodb://b:Summer2024@db.example.com/orders?tlsAllowInvalidCertificates=true', 'tlsAllowInvalidCertificates=true'),
    ('Data Source=SQL01\\SQLEXPRESS;User ID=b;Password=Summer2024', 'SQL01\\SQLEXPRESS'),
    ('<identity userName="ACME\\billing" password="Summer2024" />', 'ACME\\billing'),
    ('password_rules:\n  - name: uppercase\n', 'uppercase'),
    ('secrets:\n  db_password:\n    file: secrets/db.txt\n    environment: DB_PASSWORD\n', 'secrets/db.txt DB_PASSWORD'),
    ('password_policy:\n  charset: utf8mb4\n', 'utf8mb4'),
]


@pytest.mark.parametrize(("value", "beside"), HARMLESS)
@pytest.mark.parametrize("declared", [True, False])
def test_a_reported_harmless_value_stays_visible(value: str, beside: str, declared: bool) -> None:
    assert mask(beside, [value, *secret_parts(value, declared=declared)]) == beside


@pytest.mark.parametrize("value", ["password=%" + "25" * 1200, 'password="&#' + "9" * 5000 + ';"'])
def test_hostile_escapes_do_not_break_the_check(value: str) -> None:
    assert secret_parts(value, declared=True)


def test_a_password_in_entities_and_quotes_is_cut_out_of_an_answer() -> None:
    value = '<add connectionString="Server=db.example.com;Password=&quot;Summer2024&quot;;Database=orders" />'
    answer = '{"login": "Summer2024", "parts": ["db.example.com", "orders"]}'
    shown = masked_answer(answer, [value, *secret_parts(value, declared=True)])[1]
    assert shown == {"login": "***", "parts": ["db.example.com", "orders"]}


@pytest.mark.parametrize("name", ["ini", "json", "yaml", "name"])
def test_long_runs_are_read_in_linear_time(name: str) -> None:
    spaces = " " * 60_000
    value = {
        "ini": f"[passwords]\na = x{spaces}y\n",
        "json": f'{{"password": "x{spaces}y"}}',
        "yaml": f'password: "x{spaces}y"\n',
        "name": '{"' + "password_" * 7_000 + '": {"a": "Summer2024"}}',
    }[name]
    started = time.process_time()
    secret_parts(value, declared=True)
    assert time.process_time() - started < 3
