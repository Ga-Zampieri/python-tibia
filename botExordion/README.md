# Exordion

Qualidade de vida para Tibia 7.4 em OTservs, no Windows 10/11: hotkeys de runa, treino AFK, pesca e rotinas de manutenção. Confira as regras do seu server antes de usar, porque muitos proíbem macros.

## Instalação

1. Instale o Python 3.12 ou superior.
2. Execute `install.bat`. Ele instala as dependências e cria o atalho `app.bat.lnk` com os caminhos da sua máquina.

## Como abrir

Use o atalho `app.bat.lnk`. Ele abre direto pelo `pythonw`, sem terminal. O bot não precisa mais de administrador, a não ser que o próprio jogo rode como administrador: aí o Windows só deixa o bot enviar input se ele também rodar assim.

O atalho não vai para o git. Em outro computador, ou se mover a pasta do projeto, execute `install.bat` de novo para recriá-lo.

Para ver a saída no terminal, use `run.bat`. Os erros ficam em `logs/exordion.log`, e a tela Ajustes abre a pasta.

## Módulos

| Módulo | O que faz |
|---|---|
| Treino | Ataca pela battle list, nos modos Summon e Normal. |
| Pesca | Pesca em segundo plano dentro de uma área, só onde há água, num ritmo variado. Não bloqueia seu mouse. |
| Macros | Runa normal, self use e puxar item por hotkey. |
| Loot | Com o loot aberto, cada aperto do atalho pega os itens aprendidos, rola a janela atrás do resto, abre as bags aprendidas, fecha a janela e termina. |
| Repetidor | Repete uma macro ou tecla em intervalo fixo, mesmo com o jogo atrás. |
| Alarme | Toca som e para os módulos AFK se a battle list mudar. |
| Auto Healing | Cura por regras de HP e mana, comer e anti-idle. |
| Rune Maker | Blank rune para a mão, conjura e guarda a runa. Para e avisa quando as blanks acabam. |

## Teclas

- `ESC` para tudo, em qualquer janela.
- Grudado no jogo (Ajustes > Janela do jogo), o bot acompanha a janela do jogo e vem para frente quando o jogo ganha o foco, sem tirar o foco dele. Arrastar o bot muda o lugar onde ele fica.
- Com o jogo na frente, um painel pequeno no canto mostra os módulos ligados e os atalhos. O mouse passa através dele; dá para desligar ou mudar de canto em Ajustes.
- Cada módulo pode ter um atalho para ligar e desligar, com Ctrl, Alt e Shift, definido em Ajustes > Atalhos. Eles funcionam em qualquer janela, menos o do Loot, que exige o jogo na frente, e ficam salvos no perfil.
- Por padrão, `Shift+F1` liga e desliga as macros. Útil para digitar no chat se você usa letras como hotkey.
- As hotkeys das macros só disparam com o jogo em primeiro plano.
- Macros e atalhos aceitam botões do mouse: `M2` (direito), `M3` (rodinha), `M4` e `M5` (laterais). O clique chega ao jogo também, então prefira M4 e M5; o M2 dispara a cada clique direito.

## Auto Healing

1. Com vida e mana cheias, selecione cada barra reta, a que fica ao lado do coração. Pode sobrar em volta: o bot acha a barra. Os arcos em volta do personagem não servem.
2. Confira na tela se a porcentagem lida bate com a do jogo.
3. Monte as regras: quando, o que usar (macro, tecla ou magia) e o intervalo. **Testar** executa na hora.
4. Ligue na tela inicial. A regra mais grave age primeiro.

## Pesca

1. Capture a vara e selecione uma área em volta da água. Pode pegar terra junto.
2. Na janela que abre, confira onde ele vai pescar. Clique num tipo de chão para aceitar ou recusar todos iguais; a correção vale para as próximas áreas.
3. Ajuste a espera mínima e a máxima. O mínimo é 1 segundo.

Antes de cada arremesso o bot confere se o ponto ainda é água. Se o personagem sair do lugar, ele avisa e espera.

## Segundo plano

- Em Ajustes > Perfil dá para renomear, exportar e importar perfis. O arquivo leva toda a configuração, inclusive o título da janela do jogo, que costuma ter o nome do personagem; importar sempre cria um perfil novo.
- A lista de itens e bags do Loot pode ser exportada e importada na tela do Loot. O arquivo leva os desenhos, que valem para o mesmo cliente, e o número da BP de cada item.
- O Loot pode separar os itens em várias BPs: adicione destinos na tela do Loot e clique no desenho de um item para escolher a BP dele.
- Macros de runa, puxar item, Loot e Rune Maker seguram só o mouse físico enquanto agem, para um movimento acidental não causar uma ação errada. O teclado continua livre, então nenhuma tecla fica presa. Se não der para segurar o mouse, o bot usa o `BlockInput`, que exige administrador.
- As ações passam por uma fila com prioridade: cura do Auto Healing, depois macros, loot, repetidor, rune maker e pesca.
- Ajustes > Input escolhe entre Automático (mensagem com o jogo atrás, cursor com ele na frente) e Só mensagem. O botão Testar input mede no seu cliente se o arraste por mensagem funciona com o jogo na frente e escolhe sozinho. Ali também ficam o ritmo dos passos, a espera pelo servidor e o modo diagnóstico.
- Com o jogo na frente e nada por cima, a leitura de barras, battle list, loot e mão lê só o pedaço da tela que precisa (uns 17 ms, contra uns 50 ms do jogo inteiro). Na primeira vez ela é comparada com a captura completa e só fica ligada se as duas baterem.
- Com o jogo na frente, a runa usa o cursor real. Com o jogo atrás, só alcançável pelo Repetidor ou pelas regras, usa mensagens.
- Se o puxar item não funcionar no seu cliente, desligue "Arrastar em segundo plano" em Macros.
- A leitura da tela tenta `PrintWindow`, que funciona com o jogo coberto. Se o cliente não responder, o bot lê a tela, e o jogo precisa ficar visível.

## Perfis

Tudo que você configura é salvo automaticamente em `config/profiles/`, um arquivo por perfil. As posições são relativas à janela do jogo, então movê-la não quebra nada. Na primeira execução, o `assets/runa_mappings.json` antigo é importado.

## Desenvolvimento

- `src/bot.py`: toda a lógica, sem dependência de interface.
- `src/ui.py`: interface em CustomTkinter.
- `src/action_manager.py`: envio de input para a janela.
- `src/battle_vision.py`: leitura de pixels.
- `src/water.py` e `src/water_editor.py`: água na área de pesca.
- `src/region_picker.py`: seleção de área em qualquer monitor.
- `src/mouse_buttons.py`: botões do mouse como hotkey.

Rode os testes com `python -m pytest -q`.
