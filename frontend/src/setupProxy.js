const { createProxyMiddleware } = require("http-proxy-middleware");

module.exports = function (app) {
  const target = "http://127.0.0.1:8000";
  app.use(
    ["/api", "/uploads"],
    createProxyMiddleware({
      target,
      changeOrigin: true,
      proxyTimeout: 180000,
      timeout: 180000,
    })
  );
};
