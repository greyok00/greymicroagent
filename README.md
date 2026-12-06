<p align="center"><img src="assets/logo.svg" width="128" alt="greymicroagent logo"></p>

# greymicroagent

A private AI assistant that runs on your own computer. You ask questions in a text window and it answers from its own knowledge base or from documents you add. Nothing is sent to a company, there is no account, and no one tracks how you use it.

## What it is

greymicroagent is a local assistant for Linux and Windows. It answers questions, reads the documents you give it, and keeps a searchable knowledge base on your machine. Web research is opt-in: it only goes online when you ask, and what it finds stays out of your knowledge base until you approve it.

A session starts three small local services: the model server, a grounding gate that adds your documents to each question, and a compressor that shortens long tool output. They use local ports 7640 to 7647, chosen automatically so two copies can run side by side. The installed build carries an inventory of its program files and checks it at every start.

The model uses a compatible GPU when one is available and falls back to the processor when it is not, so a graphics card is optional. On Windows the launcher uses Vulkan; on Linux it uses the CUDA build of the model server when present. Set GREYAGENT_NGL to pin how many layers are offloaded, or GREYAGENT_THREADS to pin the processor thread count.

## Requirements

- A 64-bit Linux or Windows computer.
- About 4 GB of free memory and 2 GB of free disk space.
- Python 3.13 or newer and Node.js 22 or newer. The Windows launcher installs both on first start.
- Two files from Releases: the program archive for your system and the model file, qwen3.5-2b-abliterated.gguf, which is about 1.2 GB.

Releases: https://github.com/greyok00/greymicroagent/releases

## Install on Linux

### The package

For Ubuntu, Debian, or a system based on them.

1. Install Node.js 22 and Python 3.13 if they are missing.

        curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
        sudo apt install -y nodejs
        sudo add-apt-repository ppa:deadsnakes/ppa
        sudo apt update
        sudo apt install -y python3.13

2. Download greymicroagent_0.7.5.4_amd64.deb and qwen3.5-2b-abliterated.gguf from Releases.
3. Install the package from the folder where it downloaded.

        sudo apt install ./greymicroagent_0.7.5.4_amd64.deb

4. Put the model where the program looks for it.

        mkdir -p ~/.greymicroagent/models
        mv qwen3.5-2b-abliterated.gguf ~/.greymicroagent/models/

5. Start it.

        greymicroagent

### The folder

Use this on any Linux system, or if you prefer not to install a package.

1. Install Python 3.13 and Node.js 22 as above.
2. Download greymicroagent_0.7.5.4_linux-x86_64.tar.gz and the model.
3. Unpack the archive into a folder.

        mkdir greymicroagent
        tar -xzf greymicroagent_0.7.5.4_linux-x86_64.tar.gz -C greymicroagent

4. Move the model into the folder's model directory.

        mv qwen3.5-2b-abliterated.gguf greymicroagent/model/

5. Start it.

        cd greymicroagent
        ./launch.sh

If a piece is missing, run ./package/greymicroagent.sh once. It installs the remaining pieces and starts the program.

## Install on Windows

The Windows download runs natively. It does not need WSL and it does not compile anything.

1. Download the .zip file and the model.
2. Extract the archive. On Windows 11, right-click the file and choose Extract All.
3. Put the model here, creating the folders if they do not exist.

        %USERPROFILE%\.greymicroagent\models\qwen3.5-2b-abliterated.gguf

4. In the extracted folder, right-click launch.ps1 and choose Run with PowerShell. If Windows blocks it, open PowerShell in that folder and run:

        powershell -ExecutionPolicy Bypass -File .\launch.ps1

5. The first start installs Python, Node.js, the Microsoft C++ runtime, and the Python packages if they are missing. It needs an internet connection the first time. Later starts are fast.

The first start also installs a starter knowledge base of command references, so /rag has something to answer from out of the box.

The launcher checks for a Vulkan-capable graphics device and offloads every layer to it when one is present. Otherwise it uses the processor. Integrated graphics share system memory, so there is no VRAM setting to make. The zip carries both x64 and ARM64 engines, each with a matching processor engine as an automatic fallback.

## Talking to it

Type a question and press Enter. The first answer can take a minute while the model loads; after that it answers faster.

The bottom of the window shows three small panels: how much the app compressed the conversation, recent activity, and the answer speed.

## Adding your own documents

These commands work on Linux and Windows. They start with /rag, short for retrieval augmented generation, the feature that lets the assistant answer from your own papers and pages.

| Command | What it does |
| --- | --- |
| /rag status | Shows what the assistant already knows |
| /rag ingest <web address or file> | Adds one web page, PDF, text file, or markdown file. It asks before saving. |
| /rag remove <word> | Shows what would be deleted. Run the same command again to delete it. |
| /rag offline on | Answers only from your own documents |
| /rag offline off | Also allows the model's general knowledge |
| /rag temp 0.1 | Sets how adventurous the answers are, from 0.0 (strict) to 0.2 (looser) |

A document is added only after you confirm, and a deletion happens only when you repeat the remove command. Nothing changes silently.

## Privacy

Answers are produced on your computer. Nothing is sent anywhere unless you ask for a web search. There is no account, no telemetry, and no cloud service.

Deep web research needs a local search helper, SearXNG, running on your computer. It works without it using direct search, but a local SearXNG makes research faster and more reliable.

## If something goes wrong

| What you see | What to do |
| --- | --- |
| "command not found: greymicroagent" | The package is not installed. Use the folder option, or install the .deb. |
| "model missing" | Put the model in ~/.greymicroagent/models/ or in the folder's model/ directory. |
| "model size" or "hash" mismatch | The download is incomplete. Download the model file again. |
| "all sessions in use" | Two copies are already running. Close one. |
| "frozen tree" message | A program file changed after install. Download the release again. |
| Node.js or Python "too old" | Install Node.js 22 and Python 3.13 as shown above. |
| launch.ps1 "cannot be loaded" on Windows | Run the PowerShell command shown in the Windows steps. |

## Automated install

If you use a coding assistant, you can give it the release link and ask it to download the archive and model, install Python 3.13 and Node.js 22 if they are missing, unpack the archive, run python3 scripts/fetch_model.py verify, and start the program with ./launch.sh. If the model check fails, stop and report it. Do not edit anything inside the state directory.

## Credits

The starter knowledge base is built from tldr-pages, licensed CC-BY-4.0 (https://github.com/tldr-pages/tldr). The model server is llama.cpp (MIT). slimtoken handles request compression, and patchright drives page reading for deep research. Full third-party license texts ship in THIRD-PARTY-NOTICES.txt.

## License

Apache License 2.0. The full text is in the LICENSE file.

Developed with AI assistance and verified with tests.
