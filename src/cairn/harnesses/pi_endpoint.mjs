// A Pi extension that cairn loads with `pi -e` for a round on a model endpoint
// (cairn invoke pi --endpoint NAME). It registers one provider with one model from
// the JSON in CAIRN_PI_ENDPOINT, so Pi needs no entry in its own models.json and
// nothing is written to Pi's configuration. The key is not in that JSON: apiKey
// names a variable ("$CAIRN_ENDPOINT_KEY"), which Pi reads from its environment.
// Without the variable the extension does nothing.
export default function (pi) {
  const raw = process.env.CAIRN_PI_ENDPOINT;
  if (!raw) return;
  const endpoint = JSON.parse(raw);
  pi.registerProvider(endpoint.provider, {
    name: endpoint.name,
    baseUrl: endpoint.baseUrl,
    apiKey: endpoint.apiKey,
    api: endpoint.api,
    models: [
      {
        type: "chat",
        id: endpoint.model,
        name: endpoint.model,
        reasoning: true,
        input: ["text"],
        cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
        contextWindow: endpoint.contextWindow,
        maxTokens: endpoint.maxTokens,
      },
    ],
  });
}
