# AutoHedge

[![Join our Discord](https://img.shields.io/badge/Discord-Join%20our%20server-5865F2?style=for-the-badge&logo=discord&logoColor=white)](https://discord.gg/VapjxpSyHC3) [![Subscribe on YouTube](https://img.shields.io/badge/YouTube-Subscribe-red?style=for-the-badge&logo=youtube&logoColor=white)](https://www.youtube.com/@kyegomez3242) [![Connect on LinkedIn](https://img.shields.io/badge/LinkedIn-Connect-blue?style=for-the-badge&logo=linkedin&logoColor=white)](https://www.linkedin.com/in/kye-g-38759a207/) [![Follow on X.com](https://img.shields.io/badge/X.com-Follow-1DA1F2?style=for-the-badge&logo=x&logoColor=white)](https://x.com/swarms_corp)


AutoHedge is an enterprise-grade autonomous agent hedge fund that trades on your behalf. It combines swarm intelligence and specialized AI agents to perform end-to-end market analysis, risk management, and execution with minimal human intervention.

**Current support:** Full autonomous trading on Solana. **Coming soon:** Coinbase and additional exchanges.

---

## Overview

AutoHedge is built to be the world's most powerful autonomous agent hedge fund. It runs continuous analysis, generates and validates trading theses, sizes risk, and executes orders across supported venues. The system is designed for institutional reliability: structured outputs, comprehensive logging, and a risk-first architecture that scales from single strategies to multi-venue, multi-asset deployment.

---

## Features

- **Multi-Agent Architecture**: Specialized agents for each stage of the trading pipeline
  - Director Agent: strategy and thesis generation
  - Quant Agent: technical and statistical analysis
  - Risk Management Agent: position sizing and risk assessment
  - Execution Agent: order generation and execution

- **Real-Time Market Analysis**: Integration with live market data for analysis and execution
- **Risk-First Design**: Built-in risk management and position sizing before any execution
- **Structured Output**: JSON-formatted recommendations and analysis for downstream systems
- **Enterprise Logging**: Detailed, configurable logging for audit and debugging
- **Extensible Framework**: Modular design for custom strategies and new venues

---

## Supported Venues

| Venue      | Status        | Notes                    |
|-----------|----------------|--------------------------|
| Solana    | Supported      | Full autonomous trading  |
| Coinbase  | Coming soon    | In development           |
| Other CEX | Roadmap        | Planned expansion        |

---

## Quick Start

### Installation

```bash
pip install -U autohedge
```

### Environment Variables

```bash
# Jupiter API (token price & search tools)
# Get a key at https://portal.jup.ag
JUPITER_API_KEY=

# OpenAI (experimental agents)
OPENAI_API_KEY=
ANTHROPIC_API_KEY=
WORKSPACE_DIR="agent_workspace"

# Trading
WALLET_PRIVATE_KEY=""
```

See `.env.example` for a full reference.

### Basic Usage

```python
autohedge 
```

---

## Architecture

AutoHedge uses a multi-agent pipeline where each agent has a defined responsibility:

```mermaid
graph TD
    A[Director Agent] --> B[Quant Agent]
    B --> C[Risk Manager]
    C --> D[Execution Agent]
    D --> E[Trade Output]
```

---

## Trading engine (stocks and options)

`autohedge.engine` turns trade proposals into orders. Agents may propose, but only plain code can approve, size and place a trade. It runs on a simulated broker or an Alpaca paper account, and cannot reach a live account.

```bash
python -m autohedge.engine.demo   # needs no account, keys or money
```

To trade stocks on an [Alpaca paper account](https://docs.alpaca.markets/us/docs/paper-trading), put its keys in `.env` as `ALPACA_PAPER_KEY_ID` and `ALPACA_PAPER_SECRET_KEY`, then:

```bash
python -m autohedge.engine.run          # also: status, halt, resume
```

It follows one simple rule on six large index funds: hold a fund while it is above its 200-day average. The program has to keep running, because it watches the stops itself.

Add `--strategy options` to trade options instead. It buys a call spread on SPY, QQQ or IWM when the trend is up and a put spread when it is down, and closes at half of the largest possible loss or gain. Use a separate paper account and a separate `--db` file for it, because each running program must be the only one trading in its account.

To run it all the time on an Ubuntu or Debian server, use the setup script. It asks for the keys, installs only what the engine needs, and restarts the program after a crash or reboot. Run it again to update.

```bash
curl -fsSL https://raw.githubusercontent.com/Nate-The-Great/AutoHedge/main/deploy/setup.sh -o setup.sh
sudo bash setup.sh
```

- **Limits** live in [`autohedge/engine/limits.toml`](autohedge/engine/limits.toml). Agents have no way to change them.
- **`Engine.submit(proposal)`** checks a proposal against every limit, picks the quantity, and places the entry order. A refusal lists every reason.
- **`Engine.tick()`** closes trades at their stop, target or approaching expiry. It also halts and closes everything if the account falls too far from its peak. Call it about once a minute while the market is open.
- **`Engine.halt(reason)`** is the kill switch, and `Engine.resume()` lifts it.
- **The journal** records every proposal, refusal and order, and cannot be edited.

Use an account that only the engine trades in. If the broker holds something the engine did not buy, it opens no new trades.

---

## Contributing

Contributions are welcome. See [Contributing Guidelines](CONTRIBUTING.md) for details.

1. Fork the repository
2. Create a feature branch (`git checkout -b feature/AmazingFeature`)
3. Commit changes (`git commit -m 'Add some AmazingFeature'`)
4. Push to the branch (`git push origin feature/AmazingFeature`)
5. Open a Pull Request

---

## License

MIT License. See [LICENSE](LICENSE) for details.

---

## Acknowledgments

- [Swarms](https://swarms.ai) for the AI agent framework

---

## Support

- Issue Tracker: [GitHub Issues](https://github.com/The-Swarm-Corporation/AutoHedge/issues)
- Community: [Discord](https://swarms.ai)

---

AutoHedge by [The Swarm Corporation](https://github.com/The-Swarm-Corporation)
