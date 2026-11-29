# Manual de Operação do Atlas Backup 4.2

## 1 Visão geral

O Atlas Backup é o sistema de cópia de segurança dos servidores da empresa. A versão 4.2 substitui a versão 4.1 e é mantida pela Equipe de Infraestrutura.

O sistema tem três componentes. O Agente Atlas é instalado em cada servidor protegido e envia os dados. O Servidor de Catálogo registra quais arquivos foram copiados e quando. O Console Web é a interface usada pelo operador para acompanhar as tarefas.

## 2 Requisitos

O Servidor de Catálogo requer o PostgreSQL 14 e 8 GB de memória. O catálogo fica gravado no banco de dados atlas_catalog. O Agente Atlas requer acesso de rede ao Servidor de Catálogo pela porta 8443, com TLS 1.2 ou superior.

As cópias são armazenadas no Repositório S3, que precisa ter o versionamento de objetos ativado.

## 3 Configuração

O arquivo agent.conf configura o Agente Atlas. Os parâmetros principais são:

- catalog_url: endereço do Servidor de Catálogo;
- retention_days: número de dias em que uma cópia é mantida. O valor padrão é 30;
- compression: nível de compressão, de 0 a 9. O valor padrão é 6.

A política de retenção é definida pelo parâmetro retention_days. Uma cópia mais antiga que o prazo é apagada do Repositório S3 pela tarefa de limpeza, que roda todos os dias às 02h00.

## 4 Operação pelo comando atlasctl

O comando atlasctl é executado no servidor protegido e conversa com o Agente Atlas.

- atlasctl backup inicia uma cópia completa;
- atlasctl status mostra a última tarefa;
- atlasctl restore recupera arquivos a partir de uma cópia.

Somente o administrador de backup pode executar atlasctl restore. O operador pode executar atlasctl status e acompanhar as tarefas no Console Web.

## 5 Procedimento de restauração

O Procedimento de restauração é executado pelo administrador de backup, nesta ordem:

1. Abrir um chamado na Central de Serviços informando o servidor e a data da cópia.
2. Localizar a cópia no Console Web e anotar o identificador da tarefa.
3. Executar atlasctl restore com o identificador da tarefa.
4. Conferir os arquivos com o comando atlasctl verify, que compara os arquivos restaurados com o registro do Servidor de Catálogo.

A restauração de um servidor inteiro leva em média 4 horas e depende da disponibilidade do Repositório S3.

## 6 Problemas conhecidos

Se o Agente Atlas não conseguir falar com o Servidor de Catálogo, a tarefa fica no estado PENDENTE e é repetida a cada 15 minutos. O erro ATL-103 indica certificado TLS vencido no Servidor de Catálogo.
