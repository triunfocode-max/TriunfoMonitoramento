# Monitoramento local de movimentações

Aplicação local para ver a câmera do Poco, marcar áreas, detectar movimentações e, se configurado, identificar visualmente itens com Gemini. O computador executa o servidor; o Poco e o computador precisam estar na mesma rede Wi-Fi.

## Executar no Windows

Para iniciar facilmente no Windows, execute `iniciar_local.bat` com duplo clique. O script instala/atualiza as dependências e inicia o painel.

Ou, no PowerShell, na pasta do projeto:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python app.py
```

O terminal mostra dois endereços. Abra **Painel local** no computador e **Acesso para celular** no Poco. Não é necessário informar chave de acesso; qualquer dispositivo conectado à mesma rede Wi-Fi poderá acessar o sistema. Se o Windows perguntar, permita Python na rede **Privada** no Firewall. Não configure redirecionamento de portas nem exponha o servidor à internet.

## Usar a câmera do Poco

1. Instale no Poco um app que compartilhe a câmera como stream IP/MJPEG, por exemplo, IP Webcam.
2. Conecte o Poco à mesma rede Wi-Fi do computador. No app, inicie o servidor da câmera e mantenha-o ativo na porta padrão 8080.
3. Na tela móvel, o sistema detecta automaticamente o IP do celular e tenta conectar ao stream `http://IP_DO_POCO:8080/video`. Se a conexão automática falhar, confirme que o servidor do IP Webcam está ativo e toque em **Conectar câmera deste celular**.
4. No painel do computador, cole o endereço do stream do app em **URL do stream do celular** e toque em **Conectar**.
5. Quando aparecer a imagem, marque as áreas no painel completo, por exemplo, “Estoque” e “Caminhão”.

O servidor local abre o stream do Poco e disponibiliza a imagem no painel. O navegador do celular não usa acesso direto à câmera, então não precisa de HTTPS para essa função; é o app IP Webcam que precisa continuar transmitindo. Alguns celulares suspendem o stream ao alternar de aplicativo. Se isso acontecer, use outro celular como câmera ou ajuste a bateria do app para permitir execução em segundo plano.

### Instalar a tela móvel como app

A tela móvel inclui manifesto PWA e pode ser instalada pelo botão **Instalar app** quando o navegador oferecer essa opção. Porém, Chrome e outros navegadores exigem HTTPS para uma PWA completa. O endereço local `http://IP_DO_COMPUTADOR:5000` funciona para monitorar pela Wi-Fi, mas pode oferecer somente **Adicionar à tela inicial** como atalho. Para instalar a PWA completa mantendo o servidor local, é necessário configurar HTTPS confiável no computador e no celular.

## Identificação com Gemini (opcional)

1. Crie uma chave no [Google AI Studio](https://aistudio.google.com/apikey).
2. Copie `.env.example` para `.env` e preencha `GEMINI_API_KEY`:

   ```powershell
   Copy-Item .env.example .env
   notepad .env
   ```

3. Reinicie o servidor. O modelo configurado em `GEMINI_MODEL` analisa uma imagem a cada 15 segundos.

O `.env` é ignorado pelo Git; não compartilhe a chave. Ao habilitar o Gemini, quadros da câmera são enviados ao Google para análise e podem consumir cota ou gerar cobrança. A identificação é estimativa visual, não valida código/SKU ou inventário.

### Analisar um vídeo gravado

Com `GEMINI_API_KEY` configurada, use **Adicionar vídeo** no painel ou **Analisar vídeo** na tela móvel. São aceitos MP4, MOV, WEBM e AVI, até 100 MB. O envio é feito ao Gemini e a análise pode levar alguns minutos, consumir cota ou gerar cobrança. O arquivo temporário é removido do computador e o arquivo enviado é removido do Gemini após o processamento; o resumo e os eventos identificados ficam no histórico local (`data/monitor.db`).

## Limitações

- Detecta movimento visual; iluminação, sombras, oclusões e áreas sobrepostas podem gerar alertas incorretos.
- Uma movimentação é registrada ao cruzar áreas nomeadas; a entrada inicial é “Fora das áreas”.
- A análise de vídeo é uma estimativa visual: pode errar horários, itens, quantidades e locais. Confira o vídeo antes de tomar decisões operacionais.
- O celular e o computador precisam permanecer na mesma rede local.
- Áreas e histórico ficam em `data/zones.json` e `data/monitor.db`.
