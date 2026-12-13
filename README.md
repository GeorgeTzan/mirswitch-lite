# MirSwitch-lite

A small-scale reproduction of MirSwitch, from the NSDI '26 paper
[A Composable Emulation Framework for Whitebox Switches](https://www.usenix.org/conference/nsdi26/presentation/miao-whitebox)
(Miao et al.). The authors did not publish their code, so we built a reduced version from the paper's description:
SONiC switches whose data plane is VPP, run as containers on one Linux virtual machine.

Georgios Tzanopoulos and Dimitrios Gkarsoudis, Department of Informatics and Telecommunications,
University of Ioannina.

- Report: [docs/report/main.pdf](docs/report/main.pdf)
- Measured results and known differences from the paper: [docs/results/README.md](docs/results/README.md)

![Components](docs/results/figures/fig-components.png)

## What is ours and what is upstream

[sonic-platform-vpp](https://github.com/sonic-net/sonic-platform-vpp) already connects SONiC to VPP (tap ports,
CPU path, SAI route and ECMP translation, VLAN interfaces). On top of it we added:

- an **environment adaptor**: a fake ONIE EEPROM and two fictional platforms with emulated fans, power supplies and
  optics that accept injected faults;
- a **semantic adaptor**: a shadow copy of the hardware's two-level forwarding table, a TCAM limit and a log of
  SAI-to-VPP translations;
- **eVPP**: an ECMP hash chosen per platform from a written specification
  ([docs/ecmp-hash.md](docs/ecmp-hash.md)) and a port-status scan;
- `mlab`, a tool that deploys leaf-spine fabrics and runs eight experiments, and a web app to operate the switches.

Vendor and platform names (MirLab) are fictional. The hash functions are our own specification, not those of any
real switching chip.

## Layout

| Path | Contents |
|---|---|
| `mirswitch/` | environment adaptor, hardware models and experiments that use them |
| `mlab/` | deployment tool and experiments |
| `mirweb/` | web app |
| `patches/` | our patches to sairedis (SAI-VPP) and VPP |
| `build/sonic/` | image build scripts and pinned versions |
| `lab/` | topologies, image Dockerfiles, host setup, service files |
| `tests/` | unit, web and integration tests |
| `docs/` | report, results, ECMP hash specification, web app guides |

## Requirements

- An Ubuntu 24.04 machine or VM with Docker. We used 8 vCPUs and 15 GB of RAM.
- Root or passwordless `sudo`. The lab creates containers and network interfaces.
- Disk space and several hours for the SONiC image builds.

## Setup

`lab/host/setup-host.sh` was written for our VM and also resizes its disk volume. Read it before running it.

```bash
sudo bash lab/host/setup-host.sh
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt

build/sonic/build.sh docker-sonic-vs
build/sonic/build.sh docker-sonic-vpp
docker load -i ~/images/docker-sonic-vs.gz
docker load -i ~/images/docker-sonic-vpp.gz
docker tag docker-sonic-vs:latest docker-sonic-vs:a6e63eae4
docker tag docker-sonic-vpp:latest docker-sonic-vpp:a6e63eae4-ba7ae9b
build/sonic/build-mir.sh
```

The source commits are listed in `build/sonic/PINNED`.

## Usage

Platforms: `vs` (stock SONiC-VS), `vpp` (stock SONiC-VPP), `mir` (ours).

```bash
.venv/bin/python -m mlab deploy --topo lab/topo/fabric-mir.yml --platform mir
.venv/bin/python -m mlab status
.venv/bin/python -m mlab destroy --topo lab/topo/fabric-mir.yml

# one experiment (e1_features ... e7_util; see mlab/exp/__init__.py)
.venv/bin/python -m mlab.exp e5_paths --platform mir --quick --out /tmp/results
```

Web app (listens on 127.0.0.1:8080; see [docs/web.md](docs/web.md) for accounts, the service file and the proxy, and
[docs/web-user-guide.md](docs/web-user-guide.md) for its use):

```bash
.venv/bin/python -m mirweb adduser <name>
.venv/bin/python -m mirweb serve
```

## Tests

```bash
.venv/bin/pytest                                # unit and web tests; no lab needed
.venv/bin/pytest -m integration --platform vs   # needs the images, docker and sudo
```

## Data

All traffic is synthetic: iperf3 streams for forwarding rate and load, and seeded UDP flows for paths and link
utilisation. Each run under `docs/results/final/` holds a `summary.json` with its parameters and source revision,
next to the per-trial or per-flow data. The tables in `docs/results/README.md` are generated from those files, and
`lab/bench/run-all.sh` reruns the whole set. All rates were measured on one shared VM and are not hardware ceilings.

Revision ids recorded in the results refer to our development history.
