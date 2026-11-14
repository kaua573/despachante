# Move os segredos do Cloud Run de "variavel de ambiente em texto puro" para o Secret Manager.
#
# Segredos tratados: SECRET_KEY, SUPER_ADMIN_TOKEN, SUPER_ADMIN_DELETE_TOKEN, DATABASE_URL.
#
# Por que: variavel de ambiente em texto puro aparece na tela do servico, no historico de
# revisoes e pode vazar em logs/diagnosticos. No Secret Manager o valor fica separado, com
# controle de quem pode ler e historico de versoes.
#
# COMO USAR (PowerShell, com o gcloud ja logado):   .\infra\segredos-cloud-run.ps1
#
# O que o script faz, nessa ordem (nao imprime nenhum valor secreto):
#   1. Le o servico atual e descobre quais dessas variaveis existem como texto puro.
#   2. Cria um segredo para cada uma, COM O MESMO VALOR (as sessoes de quem esta logado
#      continuam validas) e libera a leitura so para a conta do servico.
#   3. Mostra o resumo e, se voce confirmar, atualiza o servico para usar os segredos.
#
# Se o passo 3 falhar com um erro do gcloud, nada fica pela metade: o servico continua como estava.
# Os segredos criados no passo 2 podem ficar la (e o script pode ser rodado de novo).

$projeto = "sistema-despachante-503923"
$regiao  = "southamerica-east1"
$servico = "despachante"

# variavel de ambiente -> nome do segredo
$mapa = [ordered]@{
  "SECRET_KEY"               = "despachante-secret-key"
  "SUPER_ADMIN_TOKEN"        = "despachante-super-admin-token"
  "SUPER_ADMIN_DELETE_TOKEN" = "despachante-super-admin-delete-token"
  "DATABASE_URL"             = "despachante-database-url"
}

function Falhou { param([string]$msg) Write-Host "ERRO: $msg" -ForegroundColor Red; exit 1 }

Write-Host "1) Lendo o servico '$servico'..."
$bruto = gcloud run services describe $servico --project=$projeto --region=$regiao --format=json
if ($LASTEXITCODE -ne 0) { Falhou "nao consegui ler o servico (gcloud logado? nome do servico/regiao certos?)" }
$info = ($bruto -join "`n") | ConvertFrom-Json
$template  = $info.spec.template.spec
$variaveis = @($template.containers[0].env)

$conta = $template.serviceAccountName
if (-not $conta) {
  $numero = (gcloud projects describe $projeto --format="value(projectNumber)").Trim()
  $conta  = "$numero-compute@developer.gserviceaccount.com"
}
Write-Host "   Conta de servico que vai ler os segredos: $conta"

$migrar = @()
foreach ($nome in $mapa.Keys) {
  $v = $variaveis | Where-Object { $_.name -eq $nome }
  if (-not $v)                 { Write-Host "   $nome : nao definida no servico (pulando)"; continue }
  if ($v.valueFrom)            { Write-Host "   $nome : ja esta em segredo (pulando)"; continue }
  if ([string]::IsNullOrEmpty($v.value)) { Write-Host "   $nome : vazia (pulando)"; continue }
  Write-Host "   $nome : texto puro -> sera movida" -ForegroundColor Yellow
  $migrar += [pscustomobject]@{ Nome = $nome; Segredo = $mapa[$nome]; Valor = $v.value }
}

if ($migrar.Count -eq 0) { Write-Host "Nada para mover. Tudo ja esta protegido."; exit 0 }

Write-Host ""
Write-Host "2) Criando os segredos no Secret Manager..."
foreach ($m in $migrar) {
  gcloud secrets describe $m.Segredo --project=$projeto *> $null
  if ($LASTEXITCODE -ne 0) {
    gcloud secrets create $m.Segredo --project=$projeto --replication-policy=automatic
    if ($LASTEXITCODE -ne 0) { Falhou "nao consegui criar o segredo $($m.Segredo) (API Secret Manager ativada?)" }
  }
  # Arquivo temporario SEM quebra de linha no fim (um "| gcloud" acrescentaria CRLF e
  # alteraria o valor, o que quebraria a DATABASE_URL e derrubaria as sessoes).
  $tmp = [System.IO.Path]::GetTempFileName()
  try {
    [System.IO.File]::WriteAllText($tmp, $m.Valor)
    gcloud secrets versions add $m.Segredo --project=$projeto --data-file=$tmp | Out-Null
    if ($LASTEXITCODE -ne 0) { Falhou "nao consegui gravar o valor de $($m.Segredo)" }
  } finally {
    Remove-Item $tmp -Force -ErrorAction SilentlyContinue
  }
  gcloud secrets add-iam-policy-binding $m.Segredo --project=$projeto `
    --member="serviceAccount:$conta" --role="roles/secretmanager.secretAccessor" | Out-Null
  if ($LASTEXITCODE -ne 0) { Falhou "nao consegui liberar a leitura de $($m.Segredo) para $conta" }
  Write-Host "   $($m.Segredo) : ok"
}

Write-Host ""
$lista = ($migrar | ForEach-Object { $_.Nome }) -join ", "
Write-Host "3) Pronto para atualizar o servico: [$lista] deixam de ser texto puro e passam a vir do Secret Manager."
$resp = Read-Host "Aplicar agora? Vai gerar uma nova revisao do servico (s/n)"
if ($resp -ne "s") { Write-Host "Cancelado. Os segredos ja criados continuam no Secret Manager."; exit 0 }

$remover = ($migrar | ForEach-Object { $_.Nome }) -join ","
$usar    = ($migrar | ForEach-Object { "$($_.Nome)=$($_.Segredo):latest" }) -join ","
gcloud run services update $servico --project=$projeto --region=$regiao `
  --remove-env-vars=$remover --update-secrets=$usar
if ($LASTEXITCODE -ne 0) {
  Write-Host ""
  Write-Host "O gcloud recusou a atualizacao (o servico continua como estava)." -ForegroundColor Red
  Write-Host "Alternativa pelo console: Cloud Run > $servico > Editar e implantar nova revisao >"
  Write-Host "Variaveis e segredos > remova a variavel e adicione 'Referenciar um segredo' com o mesmo nome."
  exit 1
}

Write-Host ""
Write-Host "Concluido. Teste o login no site. Para conferir: gcloud run services describe $servico --region=$regiao" -ForegroundColor Green
Write-Host "Dica: as revisoes ANTIGAS ainda guardam os valores em texto puro na configuracao delas."
Write-Host "Se quiser, apague revisoes antigas (Cloud Run > $servico > Revisoes)."
