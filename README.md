# Caldera Plugin: Emu

## Overview:

The Emu plugin supplies Caldera with TTPs from MITRE’s Center for Threat Informed Defense (CTID) Adversary Emulation Plans.

### Context:
High-fidelity adversary emulation

<!-- ### Known Limitations: -->

## Installation:

Using the Emu plugin with Caldera will enable users to access the adversary profiles contained in the [CTID Adversary Emulation Library](https://github.com/center-for-threat-informed-defense/adversary_emulation_library). 

To run Caldera along with the Emu plugin:
1. Download Caldera as detailed in the [Installation Guide](https://github.com/apache/caldera#installation)
2. Stop Caldera and add `- emu` to the `plugins` list in `conf/local.yml` (`conf/default.yml` before the first start and with `--insecure`).
3. Start Caldera to automatically download the Adversary Emulation Library to the `data` folder of the Emu plugin. 
4. Stop Caldera. 
5. Some adversaries may require additional payloads and executables to be downloaded. Run the `download_payloads.sh` script in the folder of the plugin (`cd plugins/emu && ./download_payloads.sh`) to download these binaries to the `payloads` directory.
6. Start Caldera again. You will see the Emu plugin shown on the left sidebar of the Caldera server, and you will be able to access the Adversary Emulation Library adversary profiles from the adversaries page of the Caldera server.

The Emu plugin keeps the payloads that are already in `plugins/emu/payloads`. To get the newer files after an update, stop Caldera, delete the old payloads from that folder (keep the files that you put there yourself), start Caldera again, and run `download_payloads.sh` again.

## Dependencies/Requirements:

* The Python packages of the core framework
* `git` and access to github.com, for the first start. After a failed download, Caldera starts without the abilities and tries again at the next start.
* `curl`, `unzip`, `md5sum` and Internet access, for `download_payloads.sh`

Each emulation plan will have an adversary and a set of facts. Please ensure to select the related facts to the adversary when starting an operation.

Some payloads within the Adversary Emulation Library are encrypted. The plugin decrypts them with the scripts of the library when Caldera starts. The first time takes about a minute.

## Getting Started:

View MITRE CTID's emulation plans here: [Adversary Emulation Library](https://github.com/center-for-threat-informed-defense/adversary_emulation_library)
