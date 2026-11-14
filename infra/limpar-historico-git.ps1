# Remove do HISTORICO INTEIRO do Git o que nunca deveria ter sido versionado:
#   - despachante.db e backups/*.db  (bancos com dados de clientes)
#   - dist/, build/, installer_output/  (saida do instalador, ~230 MB)
#
# COMO USAR (PowerShell):
#   1. Garanta que tudo que voce quer manter ja foi commitado e enviado (git push).
#   2. Rode:  .\infra\limpar-historico-git.ps1
#
# O que o script faz:
#   - Guarda uma COPIA DE SEGURANCA completa do GitHub na sua Area de Trabalho.
#   - Baixa um clone novo numa pasta temporaria (NAO mexe na sua pasta atual do projeto).
#   - Limpa o historico nesse clone e mostra o resultado.
#   - So envia para o GitHub (push forcado) depois que voce digitar ENVIAR.
#
# Precisa de: Git e Python instalados.

$repoUrl       = "https://github.com/kaua573/despachante.git"
$pastaTrabalho = Join-Path $env:TEMP "despachante-limpo"
$pastaBackup   = Join-Path ([Environment]::GetFolderPath("Desktop")) "despachante-backup-antes-da-limpeza.git"

function Executar {
  param([scriptblock]$comando, [string]$erro)
  & $comando
  if ($LASTEXITCODE -ne 0) { Write-Host "ERRO: $erro" -ForegroundColor Red; exit 1 }
}

Write-Host "1) Instalando a ferramenta git-filter-repo..."
Executar { python -m pip install --user --quiet git-filter-repo } "nao consegui instalar git-filter-repo (o Python esta instalado?)"

if (Test-Path $pastaBackup) {
  Write-Host "Ja existe um backup em $pastaBackup. Renomeie ou apague essa pasta e rode de novo." -ForegroundColor Yellow
  exit 1
}

Write-Host "2) Salvando copia de seguranca do GitHub em: $pastaBackup"
Executar { git clone --mirror $repoUrl $pastaBackup } "falha ao baixar o backup (voce esta logado no GitHub?)"

if (Test-Path $pastaTrabalho) { Remove-Item -Recurse -Force $pastaTrabalho }
Write-Host "3) Baixando clone novo em: $pastaTrabalho"
Executar { git clone $repoUrl $pastaTrabalho } "falha ao clonar o repositorio"

Set-Location $pastaTrabalho
$tamanhoAntes = "{0:N1} MB" -f ((Get-ChildItem .git -Recurse -Force | Measure-Object Length -Sum).Sum / 1MB)

Write-Host "4) Limpando o historico (isso reescreve todos os commits)..."
Executar { python -m git_filter_repo --invert-paths `
  --path despachante.db --path-glob "backups/*.db" `
  --path dist --path build --path installer_output --force } "falha ao limpar o historico"

$tamanhoDepois = "{0:N1} MB" -f ((Get-ChildItem .git -Recurse -Force | Measure-Object Length -Sum).Sum / 1MB)
Write-Host ""
Write-Host "Tamanho do .git: $tamanhoAntes -> $tamanhoDepois" -ForegroundColor Green
Write-Host "Arquivos .db restantes no historico (deve estar vazio):"
git log --all --name-only --pretty=format: | Where-Object { $_ -match "\.db$" } | Sort-Object -Unique

Write-Host ""
Write-Host "ATENCAO: o proximo passo SUBSTITUI o historico no GitHub (push forcado)." -ForegroundColor Yellow
Write-Host "Se algo der errado, o backup esta em: $pastaBackup"
$resp = Read-Host "Digite ENVIAR para continuar (qualquer outra coisa cancela)"
if ($resp -ne "ENVIAR") { Write-Host "Cancelado. Nada foi enviado."; exit 0 }

# git-filter-repo remove o remote de proposito, para evitar push acidental
Executar { git remote add origin $repoUrl } "falha ao configurar o remote"
Executar { git push origin --force --all } "falha no push dos branches"
Executar { git push origin --force --tags } "falha no push das tags"

Write-Host ""
Write-Host "Pronto! Historico limpo enviado ao GitHub." -ForegroundColor Green
Write-Host ""
Write-Host "PROXIMOS PASSOS:" -ForegroundColor Cyan
Write-Host " 1. Sua pasta atual do projeto ficou 'desalinhada' do GitHub. O jeito mais seguro:"
Write-Host "    renomeie a pasta antiga, clone de novo e copie de volta (da antiga para a nova) os"
Write-Host "    arquivos locais que nao vao pro Git: despachante.db, secret.key, backups\ e app\static\uploads\."
Write-Host " 2. O GitHub ainda pode guardar copias dos commits antigos (forks, links diretos por hash)."
Write-Host "    Se os dados dos bancos antigos eram reais, deixe o repositorio PRIVADO"
Write-Host "    (Settings > General > Danger Zone) e troque as senhas dos usuarios daquele banco."
Write-Host " 3. Depois de conferir que esta tudo certo, apague o backup da Area de Trabalho."
