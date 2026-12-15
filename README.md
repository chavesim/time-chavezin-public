# Time Chavezin

Roteador local para classificar tarefas e encaminhá-las a ferramentas de IA escolhidas pelo operador. O código está separado das configurações da conta, dos prompts de clientes, dos notebooks privados e dos arquivos de estado.

## Uso local

Com Python 3.11+, rode python roteador.py --help. Para integração com Orca, configure ORCA_CLI_COMMAND ou deixe o executável no PATH. O Ollama, quando instalado, só é consultado localmente.

Integrações com Kaggle são opcionais: configure a autenticação no CLI do Kaggle, defina KAGGLE_USERNAME e, para o Wan, WAN_REFERENCE_NOTEBOOK e WAN_REFERENCE_SHA256 com seus próprios dados. Nunca coloque tokens no repositório. A cópia foi validada por sintaxe; não foram enviados jobs externos para validar a nova configuração.
