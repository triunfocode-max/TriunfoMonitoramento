# Monitoramento local de movimentações

MVP para monitorar movimento na imagem de uma câmera IP e registrar transições entre áreas nomeadas. O processamento e o histórico ficam no computador que executa o servidor.

## Requisitos

- Windows com Python 3.12 ou 3.13.
- Poco e computador conectados à mesma rede Wi-Fi.
- Um app Android que exponha a câmera como stream IP/MJPEG, por exemplo, IP Webcam.

## Executar no Windows

No PowerShell, nesta pasta:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python app.py
```

Abra no computador o endereço **Painel local** exibido no terminal.

O servidor mostra no terminal um link de acesso temporário. Abra-o no painel do computador para autenticar; depois use **Link para celular** para gerar e copiar o endereço da tela móvel. Em execução local, o celular e o computador precisam estar na mesma rede Wi-Fi.

## Publicar no Render

1. Envie o projeto para um repositório Git e crie um Blueprint no Render apontando para esse repositório; ele usará o `render.yaml` da raiz.
2. Gere um token de acesso com `python -c "import secrets; print(secrets.token_urlsafe(32))"`. Quando solicitado, informe esse valor em `CAMERA_ACCESS_TOKEN` e a chave `GEMINI_API_KEY` nos campos secretos do Render. `FLASK_SECRET_KEY` é gerada pelo Blueprint. Não envie o `.env`; o arquivo é ignorado pelo Git.
3. Após o deploy, abra `https://SEU-SERVICO.onrender.com/mobile#token=SUA_CAMERA_ACCESS_TOKEN` no celular. Autorize o uso da câmera e toque em **Iniciar câmera**. Use o link **Painel completo** para configurar áreas.

O Render não consegue acessar diretamente o stream IP privado do Poco. A página móvel usa a câmera do próprio navegador e envia um quadro JPEG por segundo ao serviço por HTTPS; não captura áudio. O Gemini analisa imagens aproximadamente a cada 15 segundos quando a chave está configurada. O uso da câmera começa somente após tocar no botão e conceder permissão.

O Blueprint usa o plano Free e armazena SQLite em `/tmp`, que é temporário no Render: histórico e áreas podem ser perdidos em reinicializações ou novos deploys. Para manter esses dados, configure um disco persistente e a variável `DATA_DIR` no Render; discos persistentes podem ter custo.

## Identificação com Gemini

1. Crie uma chave no [Google AI Studio](https://aistudio.google.com/apikey). Para o Render, cadastre-a como variável secreta `GEMINI_API_KEY` no painel do serviço.
2. Copie `.env.example` para `.env` e coloque a chave na linha `GEMINI_API_KEY`:

   ```powershell
   Copy-Item .env.example .env
   notepad .env
   ```

3. Atualize as dependências com `python -m pip install -r requirements.txt`, salve o arquivo `.env` e reinicie o servidor com `python app.py`. O modelo `gemini-3.6-flash` analisa uma imagem a cada 15 segundos e apresenta descrições visuais, quantidade estimada e área correspondente. Para selecionar outro modelo disponível na sua conta, edite `GEMINI_MODEL` no mesmo `.env`.

O `.env` local é ignorado pelo Git; não cole a chave no chat nem no repositório. A chave não é armazenada no código ou no banco. Ao habilitar o Gemini, imagens da câmera são enviadas ao Google para análise e podem consumir cota ou gerar cobrança conforme a conta/plano. Sem chave, o painel continua funcionando com a detecção local de movimento.

## Conectar o Poco localmente

1. Instale e abra no Poco um app de câmera IP compatível com stream MJPEG.
2. Inicie o stream e mantenha o celular na posição fixa, enquadrando a área de operação.
3. Use o endereço local informado pelo app; no IP Webcam, normalmente é `http://IP_DO_CELULAR:8080/video`.
4. Informe a URL no painel e selecione **Conectar**.
5. Digite o nome de uma área, selecione **Marcar área** e arraste o retângulo sobre a imagem. Crie áreas como “Estoque”, “Separação” e “Caminhão”.
6. Movimentos que cruzarem as áreas serão registrados no painel com horário, origem e destino.

O stream IP privado serve apenas para execução local; o Render não consegue acessar diretamente o endereço Wi-Fi do Poco. Não publique o stream nem configure redirecionamento de portas no roteador. Na execução local, o servidor usa o endereço privado da rede e protege endpoints com autenticação. No Render, o painel fica público por HTTPS, mas vídeo e dados continuam exigindo autenticação; compartilhe a chave/link somente com pessoas autorizadas.

## Limitações do MVP

- Detecta movimento visual; não reconhece produtos, códigos, pessoas ou quantidade de itens.
- A identificação do Gemini é uma estimativa visual, não valida código/SKU nem substitui conferência de estoque. Imagens são enviadas à API do Google somente quando `GEMINI_API_KEY` está configurada.
- O modelo analisa uma imagem a cada 15 segundos enquanto a câmera está conectada; a resposta pode demorar e depende da conexão, cota e disponibilidade do modelo.
- O link móvel e a chave de acesso mudam ao reiniciar o servidor. Mantenha o link fora de redes públicas e encaminhadores de URL.
- Um deslocamento só gera origem/destino ao entrar em uma área nomeada. A entrada inicial é registrada como “Fora das áreas”.
- Alterações de iluminação, sombras, oclusões e áreas sobrepostas podem gerar eventos incorretos. Evite áreas sobrepostas e teste o enquadramento antes de usar operacionalmente.
- A primeira inicialização da câmera é usada para estabilizar a detecção; pode levar alguns segundos.
- O histórico de movimentos e as áreas são armazenados localmente em `data/monitor.db` e `data/zones.json`.
