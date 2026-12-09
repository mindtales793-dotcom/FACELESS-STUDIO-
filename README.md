# Faceless Cloud Studio v4 · robô de vídeo

Painel web (FastAPI + FFmpeg) que transforma **narração + legendas (.SRT)** em vídeo faceless pronto, mostrando cada etapa que o robô executa.

## O que tem de novo na v4
- **Robô com processo visível**: 10 etapas (receber, ler legendas, buscar mídia, revisar, baixar, montar clipes, unir, mixar áudio, exportar, CapCut), progresso total, tempo por etapa e registro ao vivo. Dá para cancelar.
- **Fontes de mídia selecionáveis**: Pexels, Pixabay, Coverr (vídeos); Pexels, Pixabay, Unsplash, Openverse, Wikimedia Commons (fotos). Wikimedia e Openverse funcionam sem chave. Preferência vídeo/foto/misto, opções por fonte, idioma da busca e palavras extras.
- **14 templates de estilo** (Documentário, História em sépia, Noir, Mistério, Economia, Viral, Shorts, Notícia, Neon, VHS, Minimalista e os 3 baseados nos modelos Remotion: Documentário escuro, Documentário bíblico, Etiqueta de papel e apontamento) com prévia real. Cada um define cor, vinheta, grão, faixas de cinema, movimento, transição, legenda (frase ou palavra a palavra), formato e áudio. Tudo pode ser ajustado depois.
- **Destaques na tela** (aba Estilo): cartões de versículo (detecta citações como "1 Reis 11:4" na legenda), etiquetas de papel com linha tracejada apontando para a imagem (palavra-chave de cada cena) e barra de tópico no canto. Podem ser ligados em qualquer template. As posições das etiquetas são automáticas, em 4 pontos que se alternam.
- **Música de fundo**: biblioteca de trilhas, volume da música e da narração, redução automática da música quando a voz fala (ducking), fades, loop, normalização e prévia de 20 s do mix.
- **Importar no CapCut**: gera um pacote de rascunho (cenas, narração, música, legendas) com instalador.
- **Google Flow (IA)**: em cada cena, "Gerar com IA" cria uma imagem (Nano Banana) ou clipe (Veo). Veja abaixo.
- **Servidor MCP** (`mcp_server.py`) para usar a geração do Flow e consultar projetos pelo Claude.

## Rodar
**Windows (mais fácil):** instale o Python 3.11+ (marque "Add to PATH") e o FFmpeg (`winget install Gyan.FFmpeg`), extraia o zip e dê dois cliques em `INICIAR_WINDOWS.bat`. O navegador abre em http://localhost:3000.

**Manual:**
```bash
pip install -r requirements.txt     # precisa de FFmpeg instalado (com libass para legendas)
cp .env.example .env                # edite o .env com suas chaves (ou use Secrets do Replit)
python -m uvicorn main:app --port 3000
```
Docker: `docker build -t fcs . && docker run -p 3000:3000 --env-file .env -v $PWD/data:/app/data fcs`.
Defina `APP_PASSWORD` se publicar na internet. Use `DATA_DIR` em disco persistente.

## Diagnóstico do sistema

Na aba **Chaves de API & Conexões**, clique em **Executar diagnóstico** para conferir Python, dependências, FFmpeg, FFprobe, Node.js, Remotion, espaço em disco e pasta de dados. O diagnóstico é local, não instala nada e nunca exibe o conteúdo das chaves de API. Avisos de Node/Remotion só afetam a renderização de cenas animadas; FFmpeg/FFprobe são necessários para montagem de vídeo.

## Remotion real (renderização de cenas animadas)

O render de cenas usa o Remotion de verdade (React + Chromium), não um fundo estático gerado pelo FFmpeg.

**Windows**
1. Instale Node.js 20 LTS ou superior.
2. Na pasta principal do projeto, execute `INSTALAR_REMOTION_WINDOWS.bat` uma vez. O script instala as dependências e prepara o Chromium.
3. Inicie o Faceless Studio normalmente com `INICIAR_WINDOWS.bat`.
4. Na aba de estilos de vídeo, selecione um estilo, escreva o texto da cena e clique em **Renderizar Cena Remotion**.

**Linux/macOS**
```bash
cd remotion
npm install
npx remotion browser ensure
cd ..
python -m uvicorn main:app --port 3000
```

O render padrão da interface é 720p para reduzir o uso de memória e CPU. A API aceita até Full HD dentro do limite de resolução. A primeira renderização demora mais porque precisa montar o bundle do Remotion; as seguintes reutilizam o cache de cenas idênticas.

Se o Chromium não iniciar, confirme que o navegador do Remotion foi instalado e que o Node.js está no PATH. A variável opcional `REMOTION_CHROMIUM_EXECUTABLE_PATH` permite informar o caminho de um Chromium/Chrome compatível.

## Fluxo
1. **Arquivos**: narração (MP3/WAV/M4A) e SRT. Sem narração? Gere pela Fish Audio na própria aba.
2. **Mídia, Estilo, Áudio, Saída**: escolha fontes, template, música e formato (16:9, 9:16, 1:1; 720p/1080p).
3. O robô busca e pré-escolhe a mídia. Revise as cenas (trocar opção, buscar de novo, enviar arquivo seu, gerar com IA). Com **piloto automático** ele monta direto.
4. Baixe o MP4 e, se quiser, o pacote do CapCut.

## Diretor de IA: busca assertiva com mídia real (grátis)
Vem ligado na aba **Mídia**. Ele:
1. lê o **roteiro inteiro** (tema, época, lugar, personagens) antes de planejar as cenas;
2. cria para cada cena três buscas em inglês, uma busca de arquivo histórico e a lista do que **deve** e **não deve** aparecer;
3. pesquisa nos bancos e **olha as miniaturas** (nos vídeos do Pexels, 3 quadros), dando nota de 0 a 100;
4. se nada atingir a nota mínima (padrão 70), tenta novas buscas;
5. se ainda faltar, faz o que você escolheu: **deixar o prompt pronto** (padrão), **usar a melhor disponível** (nota 40 ou mais) ou **gerar imagem/vídeo no Flow**.

**Como ativar:** crie uma chave grátis em https://aistudio.google.com/app/apikey e salve como `GEMINI_API_KEY` em **Chaves de API**. Opcionais gratuitos de reserva: `GROQ_API_KEY` e `OPENROUTER_API_KEY` (somente o roteador gratuito). Sem nenhuma chave, ele monta buscas e prompts simples por palavras-chave, **sem conferir as imagens**.
Chaves grátis dos bancos (Pexels, Pixabay, Unsplash) aumentam muito o acervo.

Nas cenas: copiar o prompt, **Gerar no Flow**, baixar todos os prompts (`cena_001 ...`) e **Enviar vários arquivos** nomeados `cena_001.jpg`, `cena_002.mp4` etc. O piloto automático só monta o vídeo quando nenhuma cena fica sem mídia.

**Limites:** as cotas gratuitas mudam e podem acabar em vídeos longos; a nota é um julgamento de IA, então revise antes de publicar; fora do Pexels, o vídeo é avaliado pela miniatura. Variáveis de ajuste no `.env.example`.

### YouTube
Marque a fonte **YouTube** e escolha, no Diretor de IA, o que fazer quando os bancos não resolvem:
- **Achar o trecho e esperar confirmação** (padrão): busca candidatos, confere quadros reais, o Gemini assiste ao vídeo e marca o segundo certo. Você assiste, confirma que pode usar e o app importa o clipe (até 10 s) e um quadro.
- **Importar sozinho só Creative Commons:** importa automaticamente apenas quando os metadados do vídeo informam licença Creative Commons (CC BY). Credite o canal e o link (aparecem na lista de créditos). Os demais ficam como sugestão.
- **Não procurar.**

**Atenção:** os Termos de Serviço do YouTube restringem baixar vídeos fora dos recursos da própria plataforma, mesmo em Creative Commons, e quem reenvia vídeo alheio pode marcar uma licença errada. Confira antes de publicar. Assistir pelo link é um recurso em prévia do Gemini (somente vídeos públicos; até 8 h por dia no plano grátis). Se o download falhar, atualize o `yt-dlp` (`pip install -U "yt-dlp[default]"`) e instale o Deno (`winget install DenoLand.Deno`).

## Recursos para publicar com segurança e ganhar tempo
Tudo isto aparece sem configuração extra (o que depende de chave está indicado).

- **Créditos e licenças automáticos.** Ao terminar a montagem o app grava `creditos.txt` na pasta do projeto e mostra o texto pronto para colar na descrição do YouTube, com horário, autor, link e licença de cada mídia. Cada item é classificado como *livre*, *precisa de crédito*, *gerado por IA*, *verificar* ou *precisa de autorização* (clipe do YouTube sem Creative Commons). Avisos aparecem antes de publicar. O crédito segue a mídia que realmente entrou no vídeo.
- **Painel de cotas gratuitas** (aba **Chaves de API**). Mostra quantas chamadas cada IA e cada banco fez hoje, quais modelos estão pausados por limite e quando o app trocou de provedor. Para ver o quanto resta, defina `AI_DAILY_LIMIT_GEMINI`, `AI_DAILY_LIMIT_GROQ` ou `AI_DAILY_LIMIT_OPENROUTER` com o limite diário da sua conta.
- **Tela de revisão (storyboard).** No projeto pronto, o botão **Storyboard** mostra todas as cenas em grade com a nota de cada mídia. Dá para trocar por uma alternativa, **travar** a cena (a busca e o "refazer" não mexem nela) e **refazer só as fracas** (abaixo da nota que você escolher).
- **Biblioteca do canal.** Depois de montar, as mídias usadas ficam guardadas com palavras-chave. Nos próximos vídeos, o Diretor de IA procura primeiro nela (nota 60 ou mais) e, se ela cobre a cena, nem consulta os bancos. A licença e o autor originais são preservados. Gerencie na aba **Biblioteca do canal** e use **Guardar na biblioteca** para guardar manualmente.
- **Anti-repetição.** O Diretor de IA evita mídias usadas nos últimos N vídeos (padrão 5). É uma preferência, não uma proibição, para não deixar cenas vazias.
- **Filtro de qualidade técnica.** Antes de gastar IA, descarta mídia com marca d'água de banco pago, logotipo, resolução baixa demais ou vertical num vídeo horizontal. Quando a IA olha a miniatura, também aponta defeitos (marca d'água, logotipo, texto grande, baixa qualidade) e a nota é limitada.
- **Enquadramento inteligente 9:16.** Em vídeos verticais (ou quando o corte é grande), o recorte segue o ponto de interesse: a IA indica o foco ao avaliar e, sem ela, o app calcula onde há mais detalhe. Em vez de cortar sempre no centro.
- **Identidade visual fixa.** O Diretor de IA define um estilo, uma paleta e um personagem recorrente para o roteiro e os acrescenta a cada prompt de imagem/vídeo gerado. Você pode fixar os seus nos campos *Estilo visual* e *Personagem fixo* da aba Mídia (o seu sempre vale).
- **Fila de roteiros.** Na aba Projetos, coloque vários projetos na fila: cada um busca a mídia e, se você marcar, já monta o vídeo, um depois do outro. A fila é gravada em disco e retoma sozinha se o app reiniciar; item que falha é tentado de novo uma vez.
- **Mais bancos de mídia (desligados por padrão):** NASA (imagens e vídeos, domínio público), Biblioteca do Congresso dos EUA (só itens sem restrição conhecida) e Smithsonian Open Access (só CC0; precisa de chave grátis em https://api.data.gov/signup/, salve como `SMITHSONIAN_API_KEY`). Marque-os na lista de fontes quando o assunto for histórico, científico ou espacial.

### Google Flow via useapi.net (opcional, pago)
A [useapi.net](https://useapi.net/docs/api-google-flow-v1) é um serviço **de terceiros e pago** que expõe a sua conta do Google Flow por API (sem extensão do Chrome). Na aba **Flow AI** há o card **useapi.net**: cole o token (`USEAPI_TOKEN`), escolha a conta, os modelos (imagem: `nano-banana-2-lite` por padrão, mais barato; vídeo: `veo-3.1-lite`) e teste a conexão. Quando ativo, tem prioridade sobre o Flow Agent e a API do Gemini. Cada geração **consome créditos do Flow e da useapi.net**; o app pede uma imagem ou um vídeo por vez para não desperdiçar. Pode violar os termos do Flow e depender de mudanças no site; use uma conta separada. Não foi testado contra o serviço real neste repositório (os testes simulam as respostas).

## Fila de montagem e lote
As montagens entram numa **fila global** e rodam uma por vez (`MAX_CONCURRENT_RENDERS`, padrão 1), para não travar o computador. Quem espera fica em "Montagem na fila" e pode ser cancelado. O piloto automático usa a mesma fila.
- `POST /api/projects/render-batch` enfileira vários projetos de uma vez (sem corpo = todos os que estão prontos para montar; ou `{"ids": [...]}`) e devolve o que entrou e o que foi ignorado, com o motivo.
- `GET /api/render-queue` mostra o que está montando e o que espera.
- Se o servidor cair ou for reiniciado no meio de uma busca ou montagem, ao subir de novo o projeto volta a "pronto" com suas escolhas mantidas (antes ficava preso em "montando").

## Google Flow e MCP: como funciona de verdade
O Google Flow **não tem API pública**. Há dois caminhos no app:

**1. Flow Agent (usa a sua conta do Flow).** Ferramenta de terceiros ([kodelyx/flow-agent](https://github.com/kodelyx/flow-agent)) que roda no seu computador junto com uma extensão do Chrome.
1. Rode `INSTALAR_FLOW_AGENT_WINDOWS.bat` (baixa uma versão fixa) e siga os passos da extensão que aparecem no final.
2. Entre no Flow pelo Chrome e rode `iniciar_flow_agent.bat`.
3. No app, abra a aba **Flow AI**, ative o Flow Agent (porta 8001) e teste a conexão.
4. Para automatizar, na aba **Mídia** escolha "gerar no Flow" para quando não achar nada, e defina o máximo de gerações.

**Atenção:** o Flow Agent usa a sessão da sua conta Google, inclui um executável já compilado, pode violar os termos do Flow, pode parar de funcionar quando o site mudar e **consome seus créditos**. Prefira uma conta separada.

**2. Gemini API** (`GEMINI_API_KEY`): Nano Banana (imagem) e Veo (vídeo, `FLOW_VIDEO_MODEL`). A **geração é paga** (a cota grátis do Diretor de IA não inclui imagem nem vídeo) e os clipes não aparecem no seu projeto do Flow. O automático só usa esse caminho se você definir `FLOW_AUTO_ALLOW_PAID_API=1`.

`mcp_server.py` expõe como MCP: `flow_status`, `flow_generate_image`, `flow_generate_video`, `list_studio_projects`, `studio_project_status`. Exemplo (Claude Desktop / Claude Code):
```json
{"mcpServers": {"faceless-studio": {"command": "python", "args": ["/caminho/mcp_server.py"],
  "env": {"GEMINI_API_KEY": "...", "DATA_DIR": "/caminho/data"}}}}
```

## Importar no CapCut
Baixe o zip → extraia → feche o CapCut → rode `INSTALAR_NO_CAPCUT.bat` (precisa de Python no Windows) → abra o CapCut. O instalador faz backup do `root_meta_info.json`.
**Limites:** feito para o CapCut desktop 8.x e **não foi testado no CapCut real** (o formato muda entre versões). Cor do template, vinheta, transições, ducking e os destaques na tela (cartões, etiquetas) ficam só no MP4. Se não abrir, use `legendas.srt` e a pasta Resources manualmente.

## Busca visual inteligente e distribuição de mídia

> Os dois primeiros itens abaixo valem para a busca antiga (Diretor de IA desligado).

- **OpenRouter (OPENROUTER_API_KEY)**: interpreta cada bloco da narração junto de uma amostra do contexto geral do roteiro e retorna consultas visuais, uma descrição da cena, o tipo de mídia recomendado e uma nota de movimento de 0 a 100.
- **Fallback em cascata**: se OpenRouter não estiver configurado ou falhar, tenta Gemini (GEMINI_API_KEY); sem os dois, usa a busca tradicional por palavras-chave. O modelo pode ser definido em OPENROUTER_MODEL ou no campo de modelo da aba Mídia. A lista de modelos pode ser carregada no próprio painel.
- **Distribuição imagem/vídeo**: o controle de 0% a 100% define a quantidade-alvo de cenas em vídeo. A IA prioriza vídeo nas cenas com maior necessidade de movimento. Quando uma das fontes selecionadas não oferece o tipo desejado, a cena usa uma alternativa disponível e fica marcada como fallback.
- **Limite de clipe**: todo vídeo usado na montagem é verificado e, se necessário, cortado pelo FFmpeg para até 10 segundos (ou menos, conforme a configuração). O áudio original do B-roll é removido para não competir com a narração. Se o FFmpeg falhar, o arquivo longo não é aceito como se estivesse dentro do limite.
- **YouTube · quadro**: fonte opcional, desmarcada por padrão. Baixa apenas um trecho de até 10 segundos do candidato e extrai um quadro estático desse trecho; o clipe de vídeo não entra na timeline. Use somente conteúdo próprio ou com autorização. A existência de um link público não concede licença de reutilização.
- **Storyblocks**: a aba Biblioteca de Mídia pesquisa e mostra prévias. A autenticação usa STORYBLOCKS_API_KEY e STORYBLOCKS_API_SECRET com assinatura HMAC no servidor. As prévias não são arquivos licenciados para o render: abra a página do ativo e faça o download conforme sua licença/conta. Não coloque credenciais no navegador nem no Git.

A API de chat do OpenRouter usa o formato compatível com Chat Completions e seu catálogo de modelos é consultado em /api/v1/models. Consulte a [documentação oficial de autenticação](https://openrouter.ai/docs/api_reference/authentication), [Chat Completions](https://openrouter.ai/docs/api/api-reference/chat/send-chat-completion-request) e [catálogo de modelos](https://openrouter.ai/docs/api/api-reference/models/get-models).

## Licenças e limites
Cada mídia mostra autor, origem e licença (há lista de créditos no projeto pronto). Confira antes de monetizar. Pixabay (cache 24 h), Unsplash (rastreio de download) e Coverr (crédito) têm regras próprias, já respeitadas. Fontes: Poppins, Anton, Bebas Neue, Archivo Black, DM Serif Display, Cinzel, EB Garamond (OFL, em `static/fonts`).
Render em 1080p é pesado em servidores com pouca CPU; valide em 720p.
