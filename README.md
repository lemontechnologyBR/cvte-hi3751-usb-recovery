# TV CVTE (HiSilicon Hi3751V350) travada no logo: reset de fábrica pelo pendrive

Para TVs com placa **CVTE TP.SK529T.PB851** (HiSilicon Hi3751V350 / "V3520N0E", Android 14) que **ligam, mostram o logo e não saem dele**, por exemplo depois de desativar o launcher com `pm disable-user`, remover apps de sistema ou mexer em configurações.

O pacote faz a TV entrar sozinha no **recovery** e executar o **reset de fábrica** (apaga a partição `userdata`). Não precisa de ADB, UART, técnico nem programador de eMMC: só um pendrive e o botão da própria TV.

> Testado em 1 aparelho: **Audisat AD-43Q** (placa TP.SK529T.PB851, firmware `allupgrade_an14_V3520N0E_8G_ddr3_512X2MB_73.bin`).

## O que tem no pacote

O arquivo `.bin` tem **1 MB** e grava **somente a partição `misc`** com o comando `boot-recovery / --wipe_data`. É o mesmo comando que o bootloader e o Android usam para pedir um reset de fábrica.

**Não** contém sistema, Android, kernel, bootloader, calibração de painel nem chaves. Ele não substitui o firmware da TV.

## ⚠️ Antes de usar

- É feito para a **TP.SK529T.PB851**. O endereço da `misc` (`0x09D00000`) vem da tabela de partições dessa placa. Em outra placa, confira a tabela antes (veja "Gerar o seu próprio pacote").
- O reset de fábrica **apaga** contas, apps instalados e configurações.
- Use por sua conta e risco.

## Passo a passo

### 1. Prepare o pendrive (é aqui que a maioria falha)

O leitor de FAT do bootloader é bem mais exigente que o do Windows. No nosso caso, **o pendrive era o problema**: com outro pendrive deu certo de primeira.

- Use um pendrive **pequeno (4 a 16 GB)**, de preferência **USB 2.0** e antigo/simples.
- Formate com **MBR + FAT32**. No Windows, pelo Prompt **como administrador**:
  ```
  diskpart
  list disk
  select disk N        (N = número do PENDRIVE; confira pelo tamanho!)
  clean
  convert mbr
  create partition primary
  format fs=fat32 quick label=TV
  assign
  exit
  ```
- Na **raiz** do pendrive, coloque **um único arquivo**:
  `prontos/sk529t_pb851/1_reset_de_fabrica/allupgrade_an14_V3520N0E_8G_ddr3_512X2MB_sos.bin`
- Não renomeie. Confira se o Windows não escondeu uma extensão dupla (`.bin.bin`).

Se não funcionar, **troque de pendrive** antes de qualquer outra coisa.

### 2. Atualização forçada (modo SOS)

1. Tire a TV da tomada e espere **1 minuto**.
2. Deixe **só o pendrive** na USB, sem teclado nem outros dispositivos.
3. **Segure o botão físico da TV** (o da carcaça ou o joystick).
4. Ainda segurando, **ligue na tomada** e continue segurando uns 15–20 s.
5. Quando o LED piscar ou aparecer a tela de atualização, solte e **não desligue**.

### 3. Depois que gravar: TIRE O PENDRIVE

Com o nome `_sos`, a TV grava de novo **toda vez** que liga com o pendrive espetado e fica presa num ciclo de reset.

Depois de gravar, a TV entra no recovery, faz o reset e reinicia. **A primeira inicialização demora**: espere até ~10 minutos.

### Se ela ficar presa entrando no recovery

Use o `prontos/sk529t_pb851/2_sair_do_loop_de_recovery/…_sos.bin` do mesmo jeito. Ele grava a `misc` zerada e cancela o comando pendente. Tire o pendrive depois.

## Gerar o seu próprio pacote

Precisa de Python 3, sem bibliotecas extras.

```
# sem dump, usando a tabela conhecida da placa:
python montar_firmware_cvte.py --board sk529t_pb851 --parts misc:wipe --soft-version 1014152829 --out allupgrade_an14_V3520N0E_8G_ddr3_512X2MB_sos.bin

# com o dump da sua TV (pasta com bootargs.img e as partições .img):
python montar_firmware_cvte.py --dump PASTA_DO_DUMP --parts misc:wipe --soft-version 1014152829 --out saida.bin
```

Modos por partição: `misc:wipe` (reset de fábrica), `misc:zero` (cancela o recovery), `nome:raw` e `nome:sparse` (gravam uma imagem do dump; precisa de `--dump`). Partições de bootloader, calibração e chaves são recusadas sem `--allow-protected`.

O script termina sempre **simulando o gravador do bootloader** sobre o arquivo final e conferindo o md5 do que seria gravado.

### Nome do arquivo

O bootloader procura o nome que está no `ro.cvte.upgradebin_name` da TV:

- `allupgrade_<...>_73.bin`: grava só se a versão do arquivo for **diferente** da que está na TV.
- `allupgrade_<...>_sos.bin`: grava **sempre**, sem checar versão. É o recomendado para recuperação.

Para outro firmware/placa, troque o `allupgrade_an14_V3520N0E_8G_ddr3_512X2MB` pelo nome da sua TV.

## Formato do arquivo (levantado por engenharia reversa do bootloader)

Cabeçalho big-endian, magic `LOAD`, CRC-32/MPEG-2 do cabeçalho, tamanho total, identificação (vendor 3, hard_version `0x57E9` = DDR3/2025, soft_version) e uma entrada de 32 bytes por partição: tamanho, offset no arquivo, início e fim na eMMC, tipo de flash (2 = eMMC). Cada imagem vem precedida de `tamanho + CRC`. Detalhes no começo do `montar_firmware_cvte.py`.

## Outras coisas descobertas nessa placa

- A UART de debug vem **desligada de fábrica** (`ro.CVT_EN_UART_VALUE=0`). O bootloader só abre o console se achar `TVROBOT.cvt` no pendrive.
- Atalhos do menu de fábrica (só funcionam com o Android de pé): **MENU 1 1 4 7**, **MENU 2 0 0 8**. No teclado USB, MENU é a tecla de contexto (▤).
- Um **boot frio** (tirar da tomada) é necessário. Reiniciar pelo controle ou Ctrl+Alt+Del pode fazer o bootloader pular a checagem do pendrive.
