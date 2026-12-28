# Frontend Unit Tests

Use Node.js 22.13+ within Node 22 and the dependencies installed by the
[frontend setup](../README.md). The existing [test script](../package.json)
runs `vitest run`; it is not a placeholder.

Run from `frontend/`:

```powershell
npm test
npm test -- src/components/McpAppFrame.test.tsx
npm test -- src/utils/sandboxProxy.test.ts
```

The first command runs the unit suite; the others select existing tests.
No additional test packages or configuration files are needed.

## Optional VS Code Discovery

Open the monorepo root. If the Vitest extension is already available in VS Code,
use the Testing panel to refresh discovery and run a frontend test. Point its
workspace/project selection at `frontend/` if it does not find the tests.

The current root `.vscode/` contains MCP configuration, not shared test-discovery
settings or extension recommendations. The existing [vite.config.ts](../vite.config.ts)
is the frontend configuration; there is no separate Vitest configuration to
create for these commands. If editor discovery fails, run the focused command
above to distinguish an extension-discovery issue from a test failure.

For backend unit test commands, see the root [contribution guide](../../CONTRIBUTING.md).
