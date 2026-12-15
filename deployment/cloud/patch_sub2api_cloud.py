"""Apply Flow Video/Image Gateway + a6api/OpenAI/Gemini Multi-Protocol + 48h TTL + Quota UI patches to Sub2API v0.1.185."""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess


FLOW_HUB_COMPAT_GO = """package routes

import (
	"crypto/subtle"
	"encoding/json"
	"io"
	"net/http"
	"os"
	"strings"
	"time"

	"github.com/gin-gonic/gin"
)

func resolveFlowHubTarget() (string, string) {
	baseURL := strings.TrimRight(strings.TrimSpace(os.Getenv("FLOW_HUB_BASE_URL")), "/")
	secret := strings.TrimSpace(os.Getenv("FLOW_CLUSTER_SECRET"))
	if baseURL == "" || secret == "" {
		if raw, err := os.ReadFile("/etc/flow-hub/hub.json"); err == nil {
			var doc struct {
				Port          int    `json:"port"`
				ClusterSecret string `json:"cluster_secret"`
			}
			if json.Unmarshal(raw, &doc) == nil {
				if baseURL == "" && doc.Port > 0 {
					baseURL = "http://127.0.0.1:" + strings.TrimSpace(jsonNumberString(doc.Port))
				}
				if secret == "" {
					secret = strings.TrimSpace(doc.ClusterSecret)
				}
			}
		}
	}
	if baseURL == "" {
		baseURL = "http://127.0.0.1:18100"
	}
	return baseURL, secret
}

func jsonNumberString(n int) string {
	b, _ := json.Marshal(n)
	return string(b)
}

func proxyAuthenticatedToFlowHub(c *gin.Context) {
	baseURL, secret := resolveFlowHubTarget()
	targetURL := baseURL + c.Request.URL.Path
	if c.Request.URL.RawQuery != "" {
		targetURL += "?" + c.Request.URL.RawQuery
	}

	req, err := http.NewRequestWithContext(c.Request.Context(), c.Request.Method, targetURL, c.Request.Body)
	if err != nil {
		c.JSON(http.StatusBadGateway, gin.H{"error": gin.H{"message": "Failed to build upstream request", "type": "upstream_error"}})
		return
	}
	for k, vals := range c.Request.Header {
		if strings.EqualFold(k, "Authorization") || strings.EqualFold(k, "X-Goog-Api-Key") || strings.EqualFold(k, "Host") {
			continue
		}
		for _, v := range vals {
			req.Header.Add(k, v)
		}
	}
	if secret != "" {
		req.Header.Set("X-Cluster-Secret", secret)
	}
	req.Header.Set("X-Inbound-Path", c.Request.URL.Path)
	if crid := strings.TrimSpace(c.Writer.Header().Get("X-Client-Request-ID")); crid != "" {
		req.Header.Set("X-Client-Request-ID", crid)
	}
	if idem := strings.TrimSpace(c.GetHeader("Idempotency-Key")); idem != "" {
		req.Header.Set("Idempotency-Key", idem)
	}
	fwdHost := strings.TrimSpace(c.GetHeader("X-Forwarded-Host"))
	if fwdHost == "" {
		fwdHost = c.Request.Host
	}
	if fwdHost != "" {
		req.Header.Set("X-Forwarded-Host", fwdHost)
	}
	if proto := c.GetHeader("X-Forwarded-Proto"); proto != "" {
		req.Header.Set("X-Forwarded-Proto", proto)
	} else if c.Request.TLS != nil {
		req.Header.Set("X-Forwarded-Proto", "https")
	}

	client := &http.Client{Timeout: 300 * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		c.JSON(http.StatusBadGateway, gin.H{"error": gin.H{"message": "Flow Cloud Hub unreachable", "type": "upstream_error"}})
		return
	}
	defer func() { _ = resp.Body.Close() }()

	for k, vals := range resp.Header {
		for _, v := range vals {
			c.Writer.Header().Add(k, v)
		}
	}
	c.Status(resp.StatusCode)
	_, _ = io.Copy(c.Writer, resp.Body)
}

func proxyClusterSecretOnlyToFlowHub(c *gin.Context) {
	_, secret := resolveFlowHubTarget()
	provided := strings.TrimSpace(c.GetHeader("X-Cluster-Secret"))
	if secret == "" || provided == "" || subtle.ConstantTimeCompare([]byte(provided), []byte(secret)) != 1 {
		c.JSON(http.StatusUnauthorized, gin.H{"error": gin.H{"message": "invalid cluster secret", "type": "authentication_error"}})
		return
	}
	proxyAuthenticatedToFlowHub(c)
}
"""

FLOW_VIDEO_BILLING_GO = r"""package handler

import (
	"bytes"
	"encoding/json"
	"io"
	"math"
	"net/http"
	"os"
	"regexp"
	"strconv"
	"strings"
	"time"

	pkghttputil "github.com/Wei-Shaw/sub2api/internal/pkg/httputil"
	middleware2 "github.com/Wei-Shaw/sub2api/internal/server/middleware"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
	"github.com/tidwall/gjson"
	"go.uber.org/zap"
)

var flowDigitsPrefixRe = regexp.MustCompile(`^([0-9]+(?:\.[0-9]+)?)`)
var flowHubSubmitHTTPClient = &http.Client{Timeout: 45 * time.Second}
var flowHubStreamHTTPClient = &http.Client{Timeout: 300 * time.Second}

func resolveFlowHubInternalTarget() (string, string) {
	baseURL := strings.TrimRight(strings.TrimSpace(os.Getenv("FLOW_HUB_BASE_URL")), "/")
	secret := strings.TrimSpace(os.Getenv("FLOW_CLUSTER_SECRET"))
	if baseURL == "" || secret == "" {
		if raw, err := os.ReadFile("/etc/flow-hub/hub.json"); err == nil {
			var doc struct {
				Port          int    `json:"port"`
				ClusterSecret string `json:"cluster_secret"`
			}
			if json.Unmarshal(raw, &doc) == nil {
				if baseURL == "" && doc.Port > 0 {
					baseURL = "http://127.0.0.1:" + strconv.Itoa(doc.Port)
				}
				if secret == "" {
					secret = strings.TrimSpace(doc.ClusterSecret)
				}
			}
		}
	}
	if baseURL == "" {
		baseURL = "http://127.0.0.1:18100"
	}
	return baseURL, secret
}

func parseFlowFlexibleSeconds(body []byte) int {
	if !gjson.ValidBytes(body) {
		return 0
	}
	paths := []string{
		"duration",
		"seconds",
		"duration_seconds",
		"durationSeconds",
		"parameters.durationSeconds",
		"parameters.duration_seconds",
		"parameters.duration",
		"config.durationSeconds",
		"config.duration_seconds",
		"config.duration",
	}
	for _, p := range paths {
		v := gjson.GetBytes(body, p)
		if !v.Exists() {
			continue
		}
		if v.Type == gjson.Number {
			n := int(math.Ceil(v.Float()))
			if n > 0 {
				return n
			}
		} else if v.Type == gjson.String {
			s := strings.TrimSpace(strings.ToLower(v.String()))
			if m := flowDigitsPrefixRe.FindStringSubmatch(s); len(m) > 1 {
				if f, err := strconv.ParseFloat(m[1], 64); err == nil && f > 0 {
					return int(math.Ceil(f))
				}
			}
		}
	}
	return 0
}

func parseFlowResolution(body []byte) string {
	if gjson.ValidBytes(body) {
		for _, p := range []string{"resolution", "parameters.resolution", "config.resolution"} {
			s := strings.ToLower(strings.TrimSpace(gjson.GetBytes(body, p).String()))
			switch s {
			case "480p", "360p":
				return service.VideoBillingResolution480P
			case "720p":
				return service.VideoBillingResolution720P
			case "1080p", "4k":
				return service.VideoBillingResolution1080P
			}
		}
	}
	return service.VideoBillingResolution720P
}

func (h *OpenAIGatewayHandler) selectFlowGeminiVideoAccount(
	c *gin.Context,
	apiKey *service.APIKey,
	seed []byte,
	requestedModel string,
) (*service.Account, func(), error) {
	sessionHash := h.gatewayService.GenerateExplicitSessionHash(c, seed)
	candidates := []string{strings.TrimSpace(requestedModel), "omni-1.2-flash"}
	var lastErr error
	for _, modelCand := range candidates {
		if modelCand == "" {
			continue
		}
		sel, _, err := h.gatewayService.SelectAccountWithSchedulerForCapability(
			c.Request.Context(),
			apiKey.GroupID,
			"",
			sessionHash,
			modelCand,
			nil,
			service.OpenAIUpstreamTransportHTTPSSE,
			"",
			false,
			false,
			false,
			service.PlatformGemini,
		)
		if err != nil {
			lastErr = err
			continue
		}
		if sel != nil && sel.Account != nil {
			release := func() {
				if sel.Acquired && sel.ReleaseFunc != nil {
					sel.ReleaseFunc()
				}
			}
			return sel.Account, release, nil
		}
	}
	return nil, func() {}, lastErr
}

func buildFlowHubProxyRequest(c *gin.Context, method, targetPath string, body []byte) (*http.Request, error) {
	baseURL, secret := resolveFlowHubInternalTarget()
	targetURL := baseURL + targetPath
	if c.Request.URL.RawQuery != "" {
		targetURL += "?" + c.Request.URL.RawQuery
	}
	var reader io.Reader
	if body != nil {
		reader = bytes.NewReader(body)
	}
	req, err := http.NewRequestWithContext(c.Request.Context(), method, targetURL, reader)
	if err != nil {
		return nil, err
	}
	for k, vals := range c.Request.Header {
		if strings.EqualFold(k, "Authorization") || strings.EqualFold(k, "X-Goog-Api-Key") || strings.EqualFold(k, "Host") || strings.EqualFold(k, "Content-Length") {
			continue
		}
		for _, v := range vals {
			req.Header.Add(k, v)
		}
	}
	if secret != "" {
		req.Header.Set("X-Cluster-Secret", secret)
	}
	req.Header.Set("X-Inbound-Path", c.Request.URL.Path)
	if crid := strings.TrimSpace(c.Writer.Header().Get("X-Client-Request-ID")); crid != "" {
		req.Header.Set("X-Client-Request-ID", crid)
	}
	if idem := strings.TrimSpace(c.GetHeader("Idempotency-Key")); idem != "" {
		req.Header.Set("Idempotency-Key", idem)
	}
	fwdHost := strings.TrimSpace(c.GetHeader("X-Forwarded-Host"))
	if fwdHost == "" {
		fwdHost = c.Request.Host
	}
	if fwdHost != "" {
		req.Header.Set("X-Forwarded-Host", fwdHost)
	}
	if proto := c.GetHeader("X-Forwarded-Proto"); proto != "" {
		req.Header.Set("X-Forwarded-Proto", proto)
	} else if c.Request.TLS != nil {
		req.Header.Set("X-Forwarded-Proto", "https")
	}
	return req, nil
}

func writeFlowGoogleError(c *gin.Context, status int, msg, grpcStatus string) {
	c.JSON(status, gin.H{
		"error": gin.H{
			"code":    status,
			"message": msg,
			"status":  grpcStatus,
		},
	})
}

// FlowGeminiVideoSubmit handles POST /v1beta/models/{model}:predictLongRunning (and :generateVideos)
// with zero submit-time charge, durable Redis ownership binding, and deferred per-second billing on completion.
func (h *OpenAIGatewayHandler) FlowGeminiVideoSubmit(c *gin.Context) {
	apiKey, ok := middleware2.GetAPIKeyFromContext(c)
	if !ok {
		writeFlowGoogleError(c, http.StatusUnauthorized, "Invalid API key", "UNAUTHENTICATED")
		return
	}
	subject, ok := middleware2.GetAuthSubjectFromContext(c)
	if !ok {
		writeFlowGoogleError(c, http.StatusInternalServerError, "User context not found", "INTERNAL")
		return
	}
	subscription, _ := middleware2.GetSubscriptionFromContext(c)
	reqLog := requestLogger(c, "handler.flow_video_billing.gemini_submit", zap.Int64("user_id", subject.UserID), zap.Int64("api_key_id", apiKey.ID))

	if err := h.billingCacheService.CheckBillingEligibility(c.Request.Context(), apiKey.User, apiKey, apiKey.Group, subscription, service.QuotaPlatform(c.Request.Context(), apiKey)); err != nil {
		status, _, message, retryAfter := billingErrorDetails(err)
		if retryAfter > 0 {
			c.Header("Retry-After", strconv.Itoa(retryAfter))
		}
		writeFlowGoogleError(c, status, message, "RESOURCE_EXHAUSTED")
		return
	}

	body, err := pkghttputil.ReadRequestBodyWithPrealloc(c.Request)
	if err != nil {
		writeFlowGoogleError(c, http.StatusBadRequest, "Failed to read request body", "INVALID_ARGUMENT")
		return
	}

	rawSeg := strings.TrimPrefix(strings.TrimSpace(c.Param("modelAction")), "/")
	if rawSeg == "" {
		rawSeg = strings.TrimSpace(c.Param("model_id"))
	}
	requestedModel := rawSeg
	action := "predictLongRunning"
	if idx := strings.LastIndex(rawSeg, ":"); idx > 0 {
		requestedModel = strings.TrimSpace(rawSeg[:idx])
		action = strings.TrimSpace(rawSeg[idx+1:])
	}

	account, releaseFn, selErr := h.selectFlowGeminiVideoAccount(c, apiKey, body, requestedModel)
	if selErr != nil || account == nil {
		writeFlowGoogleError(c, http.StatusServiceUnavailable, "No eligible Flow video accounts", "UNAVAILABLE")
		return
	}
	defer releaseFn()

	createdAt := service.GrokVideoPendingCreatedAtNow()
	upstreamPath := "/v1beta/models/" + requestedModel + ":" + action
	upReq, err := buildFlowHubProxyRequest(c, http.MethodPost, upstreamPath, body)
	if err != nil {
		writeFlowGoogleError(c, http.StatusBadGateway, "Failed to build upstream request", "UNAVAILABLE")
		return
	}
	resp, err := flowHubSubmitHTTPClient.Do(upReq)
	if err != nil {
		writeFlowGoogleError(c, http.StatusBadGateway, "Flow Cloud Hub unreachable", "UNAVAILABLE")
		return
	}
	defer func() { _ = resp.Body.Close() }()
	respBody, _ := io.ReadAll(resp.Body)

	if resp.StatusCode >= 200 && resp.StatusCode < 300 && gjson.ValidBytes(respBody) {
		opName := strings.TrimSpace(gjson.GetBytes(respBody, "name").String())
		jobID := ""
		if idx := strings.LastIndex(opName, "operations/"); idx >= 0 {
			jobID = strings.TrimSpace(opName[idx+len("operations/"):])
		}
		if jobID == "" {
			jobID = strings.TrimSpace(gjson.GetBytes(respBody, "id").String())
		}
		if jobID != "" {
			mappedModel := strings.TrimSpace(account.GetMappedModel(requestedModel))
			if mappedModel == "" {
				mappedModel = requestedModel
			}
			dur := parseFlowFlexibleSeconds(body)
			res := parseFlowResolution(body)
			if err := h.gatewayService.BindGrokMediaVideoRequestAccount(c.Request.Context(), apiKey.GroupID, jobID, subject.UserID, apiKey.ID, account.ID); err != nil {
				reqLog.Warn("flow_gemini.bind_video_account_failed", zap.String("job_id", jobID), zap.Error(err))
			}
			pending := service.GrokVideoPendingBilling{
				Model:                mappedModel,
				BillingModel:         mappedModel,
				UpstreamModel:        mappedModel,
				VideoResolution:      res,
				VideoDurationSeconds: dur,
				OriginalModel:        requestedModel,
				CreatedAt:            createdAt,
			}
			if err := h.gatewayService.StoreGrokVideoPendingBilling(c.Request.Context(), jobID, subject.UserID, apiKey.ID, pending); err != nil {
				reqLog.Error("flow_gemini.store_pending_billing_failed", zap.String("job_id", jobID), zap.Error(err))
			}
		}
	}

	for k, vals := range resp.Header {
		for _, v := range vals {
			c.Writer.Header().Add(k, v)
		}
	}
	c.Data(resp.StatusCode, resp.Header.Get("Content-Type"), respBody)
}

func extractFlowOperationJobID(c *gin.Context) string {
	if opID := strings.TrimSpace(c.Param("op_id")); opID != "" {
		return opID
	}
	raw := strings.Trim(strings.TrimSpace(c.Param("opPath")), "/")
	if idx := strings.LastIndex(raw, "/"); idx >= 0 {
		return strings.TrimSpace(raw[idx+1:])
	}
	return raw
}

// FlowGeminiOperationStatus handles GET /v1beta/operations/* and GET /v1beta/models/:model/operations/:op_id
// and settles one-shot per-second video billing when `done: true` with a valid `response` (no `error`).
func (h *OpenAIGatewayHandler) FlowGeminiOperationStatus(c *gin.Context) {
	apiKey, ok := middleware2.GetAPIKeyFromContext(c)
	if !ok {
		writeFlowGoogleError(c, http.StatusUnauthorized, "Invalid API key", "UNAUTHENTICATED")
		return
	}
	subject, ok := middleware2.GetAuthSubjectFromContext(c)
	if !ok {
		writeFlowGoogleError(c, http.StatusInternalServerError, "User context not found", "INTERNAL")
		return
	}
	subscription, _ := middleware2.GetSubscriptionFromContext(c)
	reqLog := requestLogger(c, "handler.flow_video_billing.gemini_status", zap.Int64("user_id", subject.UserID), zap.Int64("api_key_id", apiKey.ID))

	jobID := extractFlowOperationJobID(c)
	if jobID == "" {
		writeFlowGoogleError(c, http.StatusNotFound, "Operation not found", "NOT_FOUND")
		return
	}
	boundAccountID, err := h.gatewayService.ResolveGrokMediaVideoRequestAccount(c.Request.Context(), apiKey.GroupID, jobID, subject.UserID, apiKey.ID)
	if err != nil || boundAccountID <= 0 {
		writeFlowGoogleError(c, http.StatusNotFound, "Operation not found", "NOT_FOUND")
		return
	}
	account, err := h.gatewayService.GetBoundGrokMediaVideoLookupAccount(c.Request.Context(), boundAccountID)
	if err != nil || account == nil {
		writeFlowGoogleError(c, http.StatusNotFound, "Operation not found", "NOT_FOUND")
		return
	}

	upReq, err := buildFlowHubProxyRequest(c, http.MethodGet, c.Request.URL.Path, nil)
	if err != nil {
		writeFlowGoogleError(c, http.StatusBadGateway, "Failed to build upstream request", "UNAVAILABLE")
		return
	}
	client := &http.Client{Timeout: 60 * time.Second}
	resp, err := client.Do(upReq)
	if err != nil {
		writeFlowGoogleError(c, http.StatusBadGateway, "Flow Cloud Hub unreachable", "UNAVAILABLE")
		return
	}
	defer func() { _ = resp.Body.Close() }()
	respBody, _ := io.ReadAll(resp.Body)

	for k, vals := range resp.Header {
		for _, v := range vals {
			c.Writer.Header().Add(k, v)
		}
	}
	c.Data(resp.StatusCode, resp.Header.Get("Content-Type"), respBody)

	if resp.StatusCode == http.StatusOK && gjson.ValidBytes(respBody) &&
		gjson.GetBytes(respBody, "done").Bool() &&
		gjson.GetBytes(respBody, "response").Exists() &&
		!gjson.GetBytes(respBody, "error").Exists() {
		dur := int(gjson.GetBytes(respBody, "metadata.duration").Int())
		if dur <= 0 {
			dur = int(gjson.GetBytes(respBody, "metadata.durationSeconds").Int())
		}
		canonModel := strings.TrimSpace(gjson.GetBytes(respBody, "metadata.model").String())
		res := strings.TrimSpace(gjson.GetBytes(respBody, "metadata.resolution").String())
		if res == "" {
			res = service.VideoBillingResolution720P
		}
		statusResult := &service.OpenAIForwardResult{
			ResponseID:           jobID,
			Model:                canonModel,
			BillingModel:         canonModel,
			UpstreamModel:        canonModel,
			VideoCount:           1,
			VideoDurationSeconds: dur,
			VideoResolution:      res,
		}
		if billResult := prepareGrokVideoCompletionBilling(c.Request.Context(), h, reqLog, apiKey, subject, jobID, statusResult); billResult != nil {
			recordGrokMediaUsage(c, h, reqLog, apiKey, subject, subscription, account, billResult, billResult.Model, nil, jobID)
		}
	}
}

// FlowGeminiFileDownload streams GET /v1beta/files/{job_id}:download and acts as a safety-net
// completion billing trigger if the client downloads before observing `done: true` on `/operations/`.
func (h *OpenAIGatewayHandler) FlowGeminiFileDownload(c *gin.Context) {
	apiKey, ok := middleware2.GetAPIKeyFromContext(c)
	if !ok {
		writeFlowGoogleError(c, http.StatusUnauthorized, "Invalid API key", "UNAUTHENTICATED")
		return
	}
	subject, ok := middleware2.GetAuthSubjectFromContext(c)
	if !ok {
		writeFlowGoogleError(c, http.StatusInternalServerError, "User context not found", "INTERNAL")
		return
	}
	subscription, _ := middleware2.GetSubscriptionFromContext(c)
	reqLog := requestLogger(c, "handler.flow_video_billing.gemini_download", zap.Int64("user_id", subject.UserID), zap.Int64("api_key_id", apiKey.ID))

	raw := strings.Trim(strings.TrimSpace(c.Param("fileAction")), "/")
	jobID := strings.Split(strings.Split(raw, ":")[0], "/")[0]
	if jobID == "" {
		writeFlowGoogleError(c, http.StatusNotFound, "File not found", "NOT_FOUND")
		return
	}
	boundAccountID, err := h.gatewayService.ResolveGrokMediaVideoRequestAccount(c.Request.Context(), apiKey.GroupID, jobID, subject.UserID, apiKey.ID)
	if err != nil || boundAccountID <= 0 {
		writeFlowGoogleError(c, http.StatusNotFound, "File not found", "NOT_FOUND")
		return
	}
	account, err := h.gatewayService.GetBoundGrokMediaVideoLookupAccount(c.Request.Context(), boundAccountID)
	if err != nil || account == nil {
		writeFlowGoogleError(c, http.StatusNotFound, "File not found", "NOT_FOUND")
		return
	}

	upReq, err := buildFlowHubProxyRequest(c, http.MethodGet, c.Request.URL.Path, nil)
	if err != nil {
		writeFlowGoogleError(c, http.StatusBadGateway, "Failed to build upstream request", "UNAVAILABLE")
		return
	}
	resp, err := flowHubStreamHTTPClient.Do(upReq)
	if err != nil {
		writeFlowGoogleError(c, http.StatusBadGateway, "Flow Cloud Hub unreachable", "UNAVAILABLE")
		return
	}
	defer func() { _ = resp.Body.Close() }()

	if resp.StatusCode == http.StatusOK || resp.StatusCode == http.StatusPartialContent {
		pending, _ := h.gatewayService.LoadGrokVideoPendingBilling(c.Request.Context(), jobID, subject.UserID, apiKey.ID)
		dur := 8
		canonModel := "omni-1.2-flash"
		res := service.VideoBillingResolution720P
		if pending != nil {
			if pending.VideoDurationSeconds > 0 {
				dur = pending.VideoDurationSeconds
			}
			if m := firstNonEmptyString(pending.BillingModel, pending.Model); m != "" {
				canonModel = m
			}
			if pending.VideoResolution != "" {
				res = pending.VideoResolution
			}
		}
		statusResult := &service.OpenAIForwardResult{
			ResponseID:           jobID,
			Model:                canonModel,
			BillingModel:         canonModel,
			UpstreamModel:        canonModel,
			VideoCount:           1,
			VideoDurationSeconds: dur,
			VideoResolution:      res,
		}
		if billResult := prepareGrokVideoCompletionBilling(c.Request.Context(), h, reqLog, apiKey, subject, jobID, statusResult); billResult != nil {
			recordGrokMediaUsage(c, h, reqLog, apiKey, subject, subscription, account, billResult, billResult.Model, nil, jobID)
		}
	}

	for k, vals := range resp.Header {
		for _, v := range vals {
			c.Writer.Header().Add(k, v)
		}
	}
	c.Status(resp.StatusCode)
	_, _ = io.Copy(c.Writer, resp.Body)
}

// FlowVideoRemix handles POST /v1/videos/:request_id/remix (and /videos/:request_id/remix),
// binding the newly created remix task ID and storing pending per-second billing metadata.
func (h *OpenAIGatewayHandler) FlowVideoRemix(c *gin.Context) {
	apiKey, ok := middleware2.GetAPIKeyFromContext(c)
	if !ok {
		h.errorResponse(c, http.StatusUnauthorized, "authentication_error", "Invalid API key")
		return
	}
	subject, ok := middleware2.GetAuthSubjectFromContext(c)
	if !ok {
		h.errorResponse(c, http.StatusInternalServerError, "api_error", "User context not found")
		return
	}
	subscription, _ := middleware2.GetSubscriptionFromContext(c)
	reqLog := requestLogger(c, "handler.flow_video_billing.remix", zap.Int64("user_id", subject.UserID), zap.Int64("api_key_id", apiKey.ID))

	if err := h.billingCacheService.CheckBillingEligibility(c.Request.Context(), apiKey.User, apiKey, apiKey.Group, subscription, service.QuotaPlatform(c.Request.Context(), apiKey)); err != nil {
		status, code, message, retryAfter := billingErrorDetails(err)
		if retryAfter > 0 {
			c.Header("Retry-After", strconv.Itoa(retryAfter))
		}
		h.errorResponse(c, status, code, message)
		return
	}

	body, err := pkghttputil.ReadRequestBodyWithPrealloc(c.Request)
	if err != nil {
		h.errorResponse(c, http.StatusBadRequest, "invalid_request_error", "Failed to read request body")
		return
	}

	sourceID := strings.TrimSpace(c.Param("request_id"))
	var account *service.Account
	releaseFn := func() {}
	if boundID, bErr := h.gatewayService.ResolveGrokMediaVideoRequestAccount(c.Request.Context(), apiKey.GroupID, sourceID, subject.UserID, apiKey.ID); bErr == nil && boundID > 0 {
		account, _ = h.gatewayService.GetBoundGrokMediaVideoLookupAccount(c.Request.Context(), boundID)
	}
	if account == nil {
		reqModel := strings.TrimSpace(gjson.GetBytes(body, "model").String())
		var selErr error
		account, releaseFn, selErr = h.selectFlowGeminiVideoAccount(c, apiKey, body, reqModel)
		if selErr != nil || account == nil {
			h.errorResponse(c, http.StatusServiceUnavailable, "account_unavailable", "No eligible Flow video accounts")
			return
		}
	}
	defer releaseFn()

	createdAt := service.GrokVideoPendingCreatedAtNow()
	upReq, err := buildFlowHubProxyRequest(c, http.MethodPost, c.Request.URL.Path, body)
	if err != nil {
		h.errorResponse(c, http.StatusBadGateway, "upstream_error", "Failed to build upstream request")
		return
	}
	resp, err := flowHubSubmitHTTPClient.Do(upReq)
	if err != nil {
		h.errorResponse(c, http.StatusBadGateway, "upstream_error", "Flow Cloud Hub unreachable")
		return
	}
	defer func() { _ = resp.Body.Close() }()
	respBody, _ := io.ReadAll(resp.Body)

	if (resp.StatusCode == http.StatusOK || resp.StatusCode == http.StatusAccepted) && gjson.ValidBytes(respBody) {
		newJobID := strings.TrimSpace(gjson.GetBytes(respBody, "id").String())
		if newJobID != "" {
			rawModel := strings.TrimSpace(gjson.GetBytes(respBody, "model").String())
			if rawModel == "" {
				rawModel = strings.TrimSpace(gjson.GetBytes(body, "model").String())
			}
			mappedModel := strings.TrimSpace(account.GetMappedModel(rawModel))
			if mappedModel == "" {
				mappedModel = firstNonEmptyString(rawModel, "omni-1.2-flash")
			}
			dur := int(gjson.GetBytes(respBody, "duration").Int())
			if dur <= 0 {
				dur = parseFlowFlexibleSeconds(respBody)
			}
			if dur <= 0 {
				dur = parseFlowFlexibleSeconds(body)
			}
			res := parseFlowResolution(respBody)
			if err := h.gatewayService.BindGrokMediaVideoRequestAccount(c.Request.Context(), apiKey.GroupID, newJobID, subject.UserID, apiKey.ID, account.ID); err != nil {
				reqLog.Warn("flow_remix.bind_video_account_failed", zap.String("job_id", newJobID), zap.Error(err))
			}
			pending := service.GrokVideoPendingBilling{
				Model:                mappedModel,
				BillingModel:         mappedModel,
				UpstreamModel:        mappedModel,
				VideoResolution:      res,
				VideoDurationSeconds: dur,
				OriginalModel:        firstNonEmptyString(rawModel, mappedModel),
				CreatedAt:            createdAt,
			}
			if err := h.gatewayService.StoreGrokVideoPendingBilling(c.Request.Context(), newJobID, subject.UserID, apiKey.ID, pending); err != nil {
				reqLog.Error("flow_remix.store_pending_billing_failed", zap.String("job_id", newJobID), zap.Error(err))
			}
		}
	}

	for k, vals := range resp.Header {
		for _, v := range vals {
			c.Writer.Header().Add(k, v)
		}
	}
	c.Data(resp.StatusCode, resp.Header.Get("Content-Type"), respBody)
}
"""


def apply_sub2api_cloud_patches(sub2api_dir: Path, base_patch_path: Path) -> dict[str, bool]:
    sub2api_dir = sub2api_dir.resolve()
    base_patch_path = base_patch_path.resolve()
    if not (sub2api_dir / "backend" / "go.mod").is_file():
        raise FileNotFoundError(f"Invalid Sub2API source directory: {sub2api_dir}")
    if not base_patch_path.is_file():
        raise FileNotFoundError(f"Base patch not found: {base_patch_path}")

    grok_media_go = sub2api_dir / "backend" / "internal" / "service" / "grok_media.go"
    content_before = grok_media_go.read_text(encoding="utf-8")
    base_applied = False
    if "grokMediaVideoRequestBindingSessionHash" not in content_before:
        lf_patch = base_patch_path.read_text(encoding="utf-8").replace("\r\n", "\n").encode("utf-8")
        subprocess.run(
            ["git", "apply", "--whitespace=nowarn", "-"],
            cwd=str(sub2api_dir),
            input=lf_patch,
            check=True,
        )
        base_applied = True

    # 1. Ensure Redis video-task ownership TTL >= 48h + OpenAI/a6api status & header pass-through in grok_media.go
    gm_text = grok_media_go.read_text(encoding="utf-8")
    ttl_patched = False
    if "flowMinVideoTaskBindingTTL" not in gm_text:
        fn_pattern = re.compile(
            r"(func\s+grokVideoPendingBillingTTL\s*\([^)]*\)\s*time\.Duration\s*\{)"
        )
        if fn_pattern.search(gm_text):
            gm_text = fn_pattern.sub(
                r"\1\n\tconst flowMinVideoTaskBindingTTL = 48 * time.Hour\n"
                r"\tif ttl := grokVideoPendingBillingTTLInner(cfg); ttl > flowMinVideoTaskBindingTTL {\n"
                r"\t\treturn ttl\n\t}\n\treturn flowMinVideoTaskBindingTTL\n}\n\n"
                r"func grokVideoPendingBillingTTLInner(cfg *config.Config) time.Duration {",
                gm_text,
                count=1,
            )
            ttl_patched = True
        else:
            replaced = gm_text.replace("grokVideoPendingBillingTTL(s.cfg)", "(48 * time.Hour)")
            if replaced != gm_text:
                gm_text = replaced
                ttl_patched = True

    # Accept both "done" and "completed" (OpenAI / a6api Unified Video API) for billing completion
    old_done_fn = 'return strings.EqualFold(strings.TrimSpace(gjson.GetBytes(statusBody, "status").String()), "done")'
    new_done_fn = (
        'st := strings.TrimSpace(gjson.GetBytes(statusBody, "status").String())\n'
        '\treturn strings.EqualFold(st, "done") || strings.EqualFold(st, "completed")'
    )
    if old_done_fn in gm_text:
        gm_text = gm_text.replace(old_done_fn, new_done_fn, 1)

    # Parse flexible `seconds` ("6", "6s", 6) / `duration_seconds` / `durationSeconds` and default Flow resolution to 720p
    old_dur_parse = (
        '\tif duration := gjson.GetBytes(body, "duration"); duration.Exists() && duration.Type == gjson.Number {\n'
        '\t\tinfo.DurationSeconds = int(duration.Int())\n'
        '\t}'
    )
    new_dur_parse = (
        '\tif duration := gjson.GetBytes(body, "duration"); duration.Exists() && duration.Type == gjson.Number {\n'
        '\t\tinfo.DurationSeconds = int(duration.Int())\n'
        '\t}\n'
        '\tif info.DurationSeconds <= 0 {\n'
        '\t\tfor _, dk := range []string{"seconds", "duration_seconds", "durationSeconds"} {\n'
        '\t\t\tv := gjson.GetBytes(body, dk)\n'
        '\t\t\tif !v.Exists() {\n'
        '\t\t\t\tcontinue\n'
        '\t\t\t}\n'
        '\t\t\tif v.Type == gjson.Number && v.Int() > 0 {\n'
        '\t\t\t\tinfo.DurationSeconds = int(v.Int())\n'
        '\t\t\t\tbreak\n'
        '\t\t\t} else if v.Type == gjson.String {\n'
        '\t\t\t\ts := strings.TrimSpace(strings.TrimSuffix(strings.TrimSpace(strings.ToLower(v.String())), "s"))\n'
        '\t\t\t\tn := 0\n'
        '\t\t\t\tokNum := len(s) > 0\n'
        '\t\t\t\tfor i := 0; i < len(s); i++ {\n'
        "\t\t\t\t\tif s[i] < '0' || s[i] > '9' {\n"
        '\t\t\t\t\t\tokNum = false\n'
        '\t\t\t\t\t\tbreak\n'
        '\t\t\t\t\t}\n'
        "\t\t\t\t\tn = n*10 + int(s[i]-'0')\n"
        '\t\t\t\t}\n'
        '\t\t\t\tif okNum && n > 0 {\n'
        '\t\t\t\t\tinfo.DurationSeconds = n\n'
        '\t\t\t\t\tbreak\n'
        '\t\t\t\t}\n'
        '\t\t\t}\n'
        '\t\t}\n'
        '\t}'
    )
    if old_dur_parse in gm_text and '"durationSeconds"' not in gm_text:
        gm_text = gm_text.replace(old_dur_parse, new_dur_parse, 1)

    old_extract_res = '\t\tif v := gjson.GetBytes(statusBody, "video.duration"); v.Exists() && v.Type == gjson.Number {'
    new_extract_res = (
        '\t\tif rStr := strings.TrimSpace(gjson.GetBytes(statusBody, "resolution").String()); rStr != "" {\n'
        '\t\t\tif normRes, ok := LookupVideoBillingResolution(rStr); ok {\n'
        '\t\t\t\tresolution = normRes\n'
        '\t\t\t}\n'
        '\t\t}\n'
        '\t\tif v := gjson.GetBytes(statusBody, "video.duration"); v.Exists() && v.Type == gjson.Number {'
    )
    if old_extract_res in gm_text and 'gjson.GetBytes(statusBody, "resolution")' not in gm_text:
        gm_text = gm_text.replace(old_extract_res, new_extract_res, 1)

    # Skip Grok-only image geometry mutation for Gemini/Nano-Banana models
    old_sanitize = "case GrokMediaEndpointImagesGenerations, GrokMediaEndpointImagesEdits:\n\t\tout, err := applyGrokImagineImageGeometry(body)"
    new_sanitize = (
        "case GrokMediaEndpointImagesGenerations, GrokMediaEndpointImagesEdits:\n"
        '\t\tif m := strings.ToLower(strings.TrimSpace(gjson.GetBytes(body, "model").String())); m != "" && !strings.HasPrefix(m, "grok") {\n'
        "\t\t\treturn body, contentType, nil\n"
        "\t\t}\n"
        "\t\tout, err := applyGrokImagineImageGeometry(body)"
    )
    if old_sanitize in gm_text and '!strings.HasPrefix(m, "grok")' not in gm_text:
        gm_text = gm_text.replace(old_sanitize, new_sanitize, 1)

    # Forward X-Inbound-Path, X-Client-Request-ID, Idempotency-Key, X-Forwarded-Host, X-Forwarded-Proto to Flow Cloud Hub
    old_auth_hdr = 'upstreamReq.Header.Set("Authorization", "Bearer "+token)'
    new_auth_hdr = (
        'upstreamReq.Header.Set("Authorization", "Bearer "+token)\n'
        '\tif c != nil && c.Request != nil {\n'
        '\t\tupstreamReq.Header.Set("X-Inbound-Path", c.Request.URL.Path)\n'
        '\t\tif crid := strings.TrimSpace(c.Writer.Header().Get("X-Client-Request-ID")); crid != "" {\n'
        '\t\t\tupstreamReq.Header.Set("X-Client-Request-ID", crid)\n'
        '\t\t}\n'
        '\t\tif idem := strings.TrimSpace(c.GetHeader("Idempotency-Key")); idem != "" {\n'
        '\t\t\tupstreamReq.Header.Set("Idempotency-Key", idem)\n'
        '\t\t}\n'
        '\t\tfwdHost := strings.TrimSpace(c.GetHeader("X-Forwarded-Host"))\n'
        '\t\tif fwdHost == "" {\n'
        '\t\t\tfwdHost = c.Request.Host\n'
        '\t\t}\n'
        '\t\tif fwdHost != "" {\n'
        '\t\t\tupstreamReq.Header.Set("X-Forwarded-Host", fwdHost)\n'
        '\t\t}\n'
        '\t\tif proto := c.GetHeader("X-Forwarded-Proto"); proto != "" {\n'
        '\t\t\tupstreamReq.Header.Set("X-Forwarded-Proto", proto)\n'
        '\t\t}\n'
        '\t}'
    )
    if old_auth_hdr in gm_text and '"X-Inbound-Path"' not in gm_text:
        gm_text = gm_text.replace(old_auth_hdr, new_auth_hdr, 1)
    elif 'upstreamReq.Header.Set("X-Inbound-Path", c.Request.URL.Path)' in gm_text and '"X-Client-Request-ID"' not in gm_text:
        gm_text = gm_text.replace(
            'upstreamReq.Header.Set("X-Inbound-Path", c.Request.URL.Path)',
            'upstreamReq.Header.Set("X-Inbound-Path", c.Request.URL.Path)\n'
            '\t\tif crid := strings.TrimSpace(c.Writer.Header().Get("X-Client-Request-ID")); crid != "" {\n'
            '\t\t\tupstreamReq.Header.Set("X-Client-Request-ID", crid)\n'
            '\t\t}\n'
            '\t\tif idem := strings.TrimSpace(c.GetHeader("Idempotency-Key")); idem != "" {\n'
            '\t\t\tupstreamReq.Header.Set("Idempotency-Key", idem)\n'
            '\t\t}',
            1,
        )

    # Respect client disconnect (HTTP 499) on Flow Gemini async video submit & MP4 stream
    # instead of detached background execution creating orphaned zombie jobs.
    old_detach_ctx = (
        "\tupstreamCtx, releaseUpstreamCtx := detachUpstreamContext(ctx)\n"
        "\tdefer releaseUpstreamCtx()"
    )
    new_detach_ctx = (
        "\tupstreamCtx, releaseUpstreamCtx := detachUpstreamContext(ctx)\n"
        "\tif account != nil && account.Platform == PlatformGemini && endpoint != GrokMediaEndpointVideoStatus {\n"
        "\t\tupstreamCtx = ctx\n"
        "\t}\n"
        "\tdefer releaseUpstreamCtx()"
    )
    if old_detach_ctx in gm_text and "endpoint != GrokMediaEndpointVideoStatus" not in gm_text:
        gm_text = gm_text.replace(old_detach_ctx, new_detach_ctx, 1)

    grok_media_go.write_text(gm_text, encoding="utf-8")

    # 1a-bis. Prevent 10x redundant Sub2API account failover & schedule penalty loops
    # against the single local Flow Cloud Hub (`127.0.0.1:18100`) in handler/grok_media.go.
    handler_grok_media_go = sub2api_dir / "backend" / "internal" / "handler" / "grok_media.go"
    if handler_grok_media_go.is_file():
        hgm_txt = handler_grok_media_go.read_text(encoding="utf-8")
        old_cap_block = (
            "\tif mediaPlatform == service.PlatformGemini {\n"
            '\t\trequiredCapability = ""\n'
            "\t}"
        )
        new_cap_block = (
            "\tif mediaPlatform == service.PlatformGemini {\n"
            '\t\trequiredCapability = ""\n'
            "\t\tmaxAccountSwitches = 1\n"
            "\t}"
        )
        if old_cap_block in hgm_txt and "maxAccountSwitches = 1" not in hgm_txt:
            hgm_txt = hgm_txt.replace(old_cap_block, new_cap_block, 1)

        old_sched_pen = "\t\t\t\tif failoverErr.ShouldReportAccountScheduleFailure() {"
        new_sched_pen = (
            "\t\t\t\tif failoverErr.ShouldReportAccountScheduleFailure() && mediaPlatform != service.PlatformGemini {"
        )
        if old_sched_pen in hgm_txt:
            hgm_txt = hgm_txt.replace(old_sched_pen, new_sched_pen, 1)

        old_lookup_stop = (
            "\t\t\t\tif endpoint.IsVideoLookupRequest() {\n"
            "\t\t\t\t\th.handleFailoverExhausted(c, failoverErr, false)\n"
            "\t\t\t\t\treturn\n"
            "\t\t\t\t}"
        )
        new_lookup_stop = (
            "\t\t\t\tif endpoint.IsVideoLookupRequest() {\n"
            "\t\t\t\t\th.handleFailoverExhausted(c, failoverErr, false)\n"
            "\t\t\t\t\treturn\n"
            "\t\t\t\t}\n"
            "\t\t\t\tif mediaPlatform == service.PlatformGemini && failoverErr.StatusCode != http.StatusUnauthorized {\n"
            "\t\t\t\t\th.handleFailoverExhausted(c, failoverErr, false)\n"
            "\t\t\t\t\treturn\n"
            "\t\t\t\t}"
        )
        if old_lookup_stop in hgm_txt and "failoverErr.StatusCode != http.StatusUnauthorized" not in hgm_txt:
            hgm_txt = hgm_txt.replace(old_lookup_stop, new_lookup_stop, 1)

        handler_grok_media_go.write_text(hgm_txt, encoding="utf-8")

    # 1b. Enable ImagesGenerations & ImagesEdits in grok_upstream_url.go for PlatformGemini
    grok_url_go = sub2api_dir / "backend" / "internal" / "service" / "grok_upstream_url.go"
    if grok_url_go.is_file():
        gu_txt = grok_url_go.read_text(encoding="utf-8")
        old_gu_switch = (
            '\t\tswitch endpoint {\n'
            '\t\tcase GrokMediaEndpointVideoStatus:\n'
            '\t\t\tpath = "v1/videos/" + url.PathEscape(requestID)\n'
            '\t\tcase GrokMediaEndpointVideoContent:\n'
            '\t\t\tpath = "v1/videos/" + url.PathEscape(requestID) + "/content"'
        )
        new_gu_switch = (
            '\t\tswitch endpoint {\n'
            '\t\tcase GrokMediaEndpointImagesGenerations:\n'
            '\t\t\tpath = "v1/images/generations"\n'
            '\t\tcase GrokMediaEndpointImagesEdits:\n'
            '\t\t\tpath = "v1/images/edits"\n'
            '\t\tcase GrokMediaEndpointVideoStatus:\n'
            '\t\t\tpath = "v1/videos/" + url.PathEscape(requestID)\n'
            '\t\tcase GrokMediaEndpointVideoContent:\n'
            '\t\t\tpath = "v1/videos/" + url.PathEscape(requestID) + "/content"'
        )
        if old_gu_switch in gu_txt and "case GrokMediaEndpointImagesGenerations:" not in gu_txt.split("func buildGrokMediaURL")[1].split("grokBaseURLValidator")[0]:
            gu_txt = gu_txt.replace(old_gu_switch, new_gu_switch, 1)
            grok_url_go.write_text(gu_txt, encoding="utf-8")

    # 2. Allow predictLongRunning & generateVideos + forwarded headers in Gemini ForwardNative
    gem_compat_go = sub2api_dir / "backend" / "internal" / "service" / "gemini_messages_compat_service.go"
    gem_url_go = sub2api_dir / "backend" / "internal" / "service" / "gemini_upstream_url.go"
    if gem_url_go.is_file():
        gu_action_txt = gem_url_go.read_text(encoding="utf-8")
        if '"predictLongRunning"' not in gu_action_txt and '"countTokens":' in gu_action_txt:
            gu_action_txt = gu_action_txt.replace(
                '\t"countTokens":           {},',
                '\t"countTokens":           {},\n\t"predictLongRunning":    {},\n\t"generateVideos":        {},',
                1,
            )
            gem_url_go.write_text(gu_action_txt, encoding="utf-8")
    if gem_compat_go.is_file():
        gc_txt = gem_compat_go.read_text(encoding="utf-8")
        old_actions = 'case "generateContent", "streamGenerateContent", "countTokens":'
        new_actions = 'case "generateContent", "streamGenerateContent", "countTokens", "predictLongRunning", "generateVideos":'
        if old_actions in gc_txt:
            gc_txt = gc_txt.replace(old_actions, new_actions, 1)
        old_goog_hdr = 'upstreamReq.Header.Set("x-goog-api-key", apiKey)'
        new_goog_hdr = (
            'upstreamReq.Header.Set("x-goog-api-key", apiKey)\n'
            '\t\t\tif c != nil && c.Request != nil {\n'
            '\t\t\t\tif crid := strings.TrimSpace(c.Writer.Header().Get("X-Client-Request-ID")); crid != "" {\n'
            '\t\t\t\t\tupstreamReq.Header.Set("X-Client-Request-ID", crid)\n'
            '\t\t\t\t}\n'
            '\t\t\t\tif idem := strings.TrimSpace(c.GetHeader("Idempotency-Key")); idem != "" {\n'
            '\t\t\t\t\tupstreamReq.Header.Set("Idempotency-Key", idem)\n'
            '\t\t\t\t}\n'
            '\t\t\t\tif c.Request.Host != "" {\n'
            '\t\t\t\t\tupstreamReq.Header.Set("X-Forwarded-Host", c.Request.Host)\n'
            '\t\t\t\t}\n'
            '\t\t\t\tif proto := c.GetHeader("X-Forwarded-Proto"); proto != "" {\n'
            '\t\t\t\t\tupstreamReq.Header.Set("X-Forwarded-Proto", proto)\n'
            '\t\t\t\t}\n'
            '\t\t\t}'
        )
        if old_goog_hdr in gc_txt and 'upstreamReq.Header.Set("X-Forwarded-Host"' not in gc_txt:
            gc_txt = gc_txt.replace(old_goog_hdr, new_goog_hdr, 1)
        elif 'upstreamReq.Header.Set("X-Forwarded-Host", c.Request.Host)' in gc_txt and '"X-Client-Request-ID"' not in gc_txt:
            gc_txt = gc_txt.replace(
                'if c.Request.Host != "" {',
                'if crid := strings.TrimSpace(c.Writer.Header().Get("X-Client-Request-ID")); crid != "" {\n'
                '\t\t\t\t\tupstreamReq.Header.Set("X-Client-Request-ID", crid)\n'
                '\t\t\t\t}\n'
                '\t\t\t\tif idem := strings.TrimSpace(c.GetHeader("Idempotency-Key")); idem != "" {\n'
                '\t\t\t\t\tupstreamReq.Header.Set("Idempotency-Key", idem)\n'
                '\t\t\t\t}\n'
                '\t\t\t\tif c.Request.Host != "" {',
                1,
            )
        gem_compat_go.write_text(gc_txt, encoding="utf-8")

    # 3. Write flow_hub_compat.go + flow_video_billing.go & wire multi-protocol routes in gateway.go
    routes_dir = sub2api_dir / "backend" / "internal" / "server" / "routes"
    (routes_dir / "flow_hub_compat.go").write_text(FLOW_HUB_COMPAT_GO, encoding="utf-8")
    handler_dir = sub2api_dir / "backend" / "internal" / "handler"
    (handler_dir / "flow_video_billing.go").write_text(FLOW_VIDEO_BILLING_GO, encoding="utf-8")

    gateway_go = routes_dir / "gateway.go"
    gw_txt = gateway_go.read_text(encoding="utf-8")
    multi_proto_patched = False

    # 3a. Enable PlatformGemini & PlatformComposite in imagesHandler + define flowAsyncImg helpers in function scope
    old_img_switch = (
        "\timagesHandler := func(c *gin.Context) {\n"
        "\t\tswitch getGroupPlatform(c) {\n"
        "\t\tcase service.PlatformOpenAI:\n"
        "\t\t\th.OpenAIGateway.Images(c)\n"
        "\t\tcase service.PlatformGrok:\n"
        "\t\t\th.OpenAIGateway.GrokImages(c)"
    )
    new_img_switch = (
        "\tflowAsyncImgSubmit := func(c *gin.Context) {\n"
        "\t\tif p := getGroupPlatform(c); p == service.PlatformGemini || p == service.PlatformComposite {\n"
        "\t\t\tproxyAuthenticatedToFlowHub(c)\n"
        "\t\t\treturn\n"
        "\t\t}\n"
        "\t\th.AsyncImage.Submit(c)\n"
        "\t}\n"
        "\tflowAsyncImgGet := func(c *gin.Context) {\n"
        '\t\tif p := getGroupPlatform(c); p == service.PlatformGemini || p == service.PlatformComposite || strings.HasPrefix(c.Param("task_id"), "imgtask_") {\n'
        "\t\t\tproxyAuthenticatedToFlowHub(c)\n"
        "\t\t\treturn\n"
        "\t\t}\n"
        "\t\th.AsyncImage.Get(c)\n"
        "\t}\n"
        "\timagesHandler := func(c *gin.Context) {\n"
        "\t\tswitch getGroupPlatform(c) {\n"
        "\t\tcase service.PlatformOpenAI:\n"
        "\t\t\th.OpenAIGateway.Images(c)\n"
        "\t\tcase service.PlatformGrok, service.PlatformGemini, service.PlatformComposite:\n"
        "\t\t\th.OpenAIGateway.GrokImages(c)"
    )
    if old_img_switch in gw_txt and "flowAsyncImgSubmit" not in gw_txt:
        gw_txt = gw_txt.replace(old_img_switch, new_img_switch, 1)
        multi_proto_patched = True

    # 3b. Route async images inside /v1 group
    old_async_routes = (
        '\t\tgateway.POST("/images/generations/async", h.AsyncImage.Submit)\n'
        '\t\tgateway.POST("/images/edits/async", h.AsyncImage.Submit)\n'
        '\t\tgateway.GET("/images/tasks/:task_id", h.AsyncImage.Get)'
    )
    new_async_routes = (
        '\t\tgateway.POST("/images/generations/async", flowAsyncImgSubmit)\n'
        '\t\tgateway.POST("/images/edits/async", flowAsyncImgSubmit)\n'
        '\t\tgateway.GET("/images/tasks/:task_id", flowAsyncImgGet)'
    )
    if old_async_routes in gw_txt and "flowAsyncImgSubmit" in gw_txt:
        gw_txt = gw_txt.replace(old_async_routes, new_async_routes, 1)
        multi_proto_patched = True

    # 3c. Add a6api singular /v1/video/generations*, /v1/videos/:request_id/remix, /v1/models/:model_id
    old_vid_tail = '\t\tgateway.GET("/videos/:request_id/content", videoContentHandler)'
    new_vid_tail = (
        '\t\tgateway.GET("/videos/:request_id/content", videoContentHandler)\n'
        '\t\tgateway.POST("/videos/:request_id/remix", proxyAuthenticatedToFlowHub)\n'
        '\t\tgateway.POST("/video/generations", videoGenerationHandler)\n'
        '\t\tgateway.GET("/video/generations/:request_id", videoStatusHandler)\n'
        '\t\tgateway.GET("/video/generations/:request_id/content", videoContentHandler)\n'
        '\t\tgateway.GET("/models/:model_id", proxyAuthenticatedToFlowHub)'
    )
    if old_vid_tail in gw_txt and '"/video/generations"' not in gw_txt:
        gw_txt = gw_txt.replace(old_vid_tail, new_vid_tail, 1)
        multi_proto_patched = True

    # 3d. Add Gemini v1beta operations & file downloads + public 24h cached image files
    old_gemini_group = (
        '\t\tgemini.GET("/models", h.Gateway.GeminiV1BetaListModels)\n'
        '\t\tgemini.GET("/models/:model", h.Gateway.GeminiV1BetaGetModel)\n'
        '\t\t// Gin treats ":" as a param marker, but Gemini uses "{model}:{action}" in the same segment.\n'
        '\t\tgemini.POST("/models/*modelAction", h.Gateway.GeminiV1BetaModels)'
    )
    new_gemini_group = (
        '\t\tgemini.GET("/models", proxyAuthenticatedToFlowHub)\n'
        '\t\tgemini.GET("/models/:model", proxyAuthenticatedToFlowHub)\n'
        '\t\tgemini.GET("/models/:model/operations/:op_id", proxyAuthenticatedToFlowHub)\n'
        '\t\tgemini.GET("/operations/*opPath", proxyAuthenticatedToFlowHub)\n'
        '\t\tgemini.GET("/files/*fileAction", proxyAuthenticatedToFlowHub)\n'
        '\t\t// Gin treats ":" as a param marker, but Gemini uses "{model}:{action}" in the same segment.\n'
        '\t\tgemini.POST("/models/*modelAction", h.Gateway.GeminiV1BetaModels)'
    )
    if old_gemini_group in gw_txt and '"/operations/*opPath"' not in gw_txt:
        gw_txt = gw_txt.replace(old_gemini_group, new_gemini_group, 1)
        multi_proto_patched = True
    elif '\t\tgemini.GET("/models", h.Gateway.GeminiV1BetaListModels)' in gw_txt:
        gw_txt = gw_txt.replace(
            '\t\tgemini.GET("/models", h.Gateway.GeminiV1BetaListModels)\n'
            '\t\tgemini.GET("/models/:model", h.Gateway.GeminiV1BetaGetModel)',
            '\t\tgemini.GET("/models", proxyAuthenticatedToFlowHub)\n'
            '\t\tgemini.GET("/models/:model", proxyAuthenticatedToFlowHub)',
            1,
        )
        multi_proto_patched = True

    # 3d-bis. Route /v1/models list & /v1/images/* for Flow Gemini/Composite groups cleanly to Flow Cloud Hub
    old_models_handler = (
        '\tmodelsHandler := func(c *gin.Context) {\n'
        '\t\tif c.Query("client_version") != "" {\n'
        '\t\t\tcodexModelsHandler(c)\n'
        '\t\t\treturn\n'
        '\t\t}\n'
        '\t\th.Gateway.Models(c)\n'
        '\t}'
    )
    new_models_handler = (
        '\tmodelsHandler := func(c *gin.Context) {\n'
        '\t\tif c.Query("client_version") != "" {\n'
        '\t\t\tcodexModelsHandler(c)\n'
        '\t\t\treturn\n'
        '\t\t}\n'
        '\t\tif p := getGroupPlatform(c); p == service.PlatformGemini || p == service.PlatformComposite {\n'
        '\t\t\tproxyAuthenticatedToFlowHub(c)\n'
        '\t\t\treturn\n'
        '\t\t}\n'
        '\t\th.Gateway.Models(c)\n'
        '\t}'
    )
    if old_models_handler in gw_txt:
        gw_txt = gw_txt.replace(old_models_handler, new_models_handler, 1)
        multi_proto_patched = True

    old_grok_img_branch = (
        "\t\tcase service.PlatformGrok, service.PlatformGemini, service.PlatformComposite:\n"
        "\t\t\th.OpenAIGateway.GrokImages(c)"
    )
    new_grok_img_branch = (
        "\t\tcase service.PlatformGemini, service.PlatformComposite:\n"
        "\t\t\tproxyAuthenticatedToFlowHub(c)\n"
        "\t\tcase service.PlatformGrok:\n"
        "\t\t\th.OpenAIGateway.GrokImages(c)"
    )
    if old_grok_img_branch in gw_txt:
        gw_txt = gw_txt.replace(old_grok_img_branch, new_grok_img_branch, 1)
        multi_proto_patched = True

    # 3e. Root aliases (without /v1 prefix) + public image file serving from 24h Cloud SSD cache
    old_root_async = (
        '\tr.POST("/images/generations/async", bodyLimit, clientRequestID, opsErrorLogger, endpointNorm, gin.HandlerFunc(apiKeyAuth), compositeTarget, requireGroupAnthropic, h.AsyncImage.Submit)\n'
        '\tr.POST("/images/edits/async", bodyLimit, clientRequestID, opsErrorLogger, endpointNorm, gin.HandlerFunc(apiKeyAuth), compositeTarget, requireGroupAnthropic, h.AsyncImage.Submit)\n'
        '\tr.GET("/images/tasks/:task_id", bodyLimit, clientRequestID, opsErrorLogger, endpointNorm, gin.HandlerFunc(apiKeyAuth), compositeTarget, requireGroupAnthropic, h.AsyncImage.Get)'
    )
    new_root_async = (
        old_root_async.replace("h.AsyncImage.Submit", "flowAsyncImgSubmit").replace("h.AsyncImage.Get", "flowAsyncImgGet")
    )
    if old_root_async in gw_txt and "flowAsyncImgSubmit" in gw_txt:
        gw_txt = gw_txt.replace(old_root_async, new_root_async, 1)

    old_root_tail = '\tr.GET("/videos/:request_id/content", bodyLimit, clientRequestID, opsErrorLogger, endpointNorm, gin.HandlerFunc(apiKeyAuth), compositeTarget, requireGroupAnthropic, videoContentHandler)'
    new_root_tail = (
        old_root_tail + "\n"
        '\tr.POST("/videos/:request_id/remix", bodyLimit, clientRequestID, opsErrorLogger, endpointNorm, gin.HandlerFunc(apiKeyAuth), compositeTarget, requireGroupAnthropic, proxyAuthenticatedToFlowHub)\n'
        '\tr.POST("/video/generations", bodyLimit, clientRequestID, opsErrorLogger, endpointNorm, gin.HandlerFunc(apiKeyAuth), compositeTarget, requireGroupAnthropic, videoGenerationHandler)\n'
        '\tr.GET("/video/generations/:request_id", bodyLimit, clientRequestID, opsErrorLogger, endpointNorm, gin.HandlerFunc(apiKeyAuth), compositeTarget, requireGroupAnthropic, videoStatusHandler)\n'
        '\tr.GET("/video/generations/:request_id/content", bodyLimit, clientRequestID, opsErrorLogger, endpointNorm, gin.HandlerFunc(apiKeyAuth), compositeTarget, requireGroupAnthropic, videoContentHandler)\n'
        '\tr.GET("/v1/images/files/*image_id", proxyAuthenticatedToFlowHub)\n'
        '\tr.GET("/images/files/*image_id", proxyAuthenticatedToFlowHub)\n'
        '\tr.GET("/v1/cluster/overview", proxyClusterSecretOnlyToFlowHub)\n'
        '\tr.GET("/v1/cluster/nodes/:node_id/diagnostics", proxyClusterSecretOnlyToFlowHub)'
    )
    if old_root_tail in gw_txt and '"/v1/images/files/*image_id"' not in gw_txt:
        gw_txt = gw_txt.replace(old_root_tail, new_root_tail, 1)
        multi_proto_patched = True
    elif '"/v1/images/files/*image_id"' in gw_txt and '"/v1/cluster/overview"' not in gw_txt:
        gw_txt = gw_txt.replace(
            '\tr.GET("/images/files/*image_id", proxyAuthenticatedToFlowHub)',
            '\tr.GET("/images/files/*image_id", proxyAuthenticatedToFlowHub)\n'
            '\tr.GET("/v1/cluster/overview", proxyClusterSecretOnlyToFlowHub)\n'
            '\tr.GET("/v1/cluster/nodes/:node_id/diagnostics", proxyClusterSecretOnlyToFlowHub)',
            1,
        )
        multi_proto_patched = True

    # 4. Ensure all video protocol routes (Remix + Gemini :predictLongRunning / operations / files) use unified per-second completion billing
    if "flowGeminiModelsAction" not in gw_txt:
        gw_txt = gw_txt.replace(
            "\tmodelsHandler := func(c *gin.Context) {",
            "\tflowGeminiModelsAction := func(c *gin.Context) {\n"
            '\t\trawAct := strings.TrimSpace(c.Param("modelAction"))\n'
            '\t\tif rawAct == "" {\n'
            '\t\t\trawAct = strings.TrimSpace(c.Param("model_id"))\n'
            "\t\t}\n"
            '\t\tif strings.HasSuffix(rawAct, ":predictLongRunning") || strings.HasSuffix(rawAct, ":generateVideos") {\n'
            "\t\t\th.OpenAIGateway.FlowGeminiVideoSubmit(c)\n"
            "\t\t\treturn\n"
            "\t\t}\n"
            "\t\th.Gateway.GeminiV1BetaModels(c)\n"
            "\t}\n"
            "\tmodelsHandler := func(c *gin.Context) {",
            1,
        )
        multi_proto_patched = True

    remix_replacements = [
        (
            'gateway.POST("/videos/:request_id/remix", proxyAuthenticatedToFlowHub)',
            'gateway.POST("/videos/:request_id/remix", h.OpenAIGateway.FlowVideoRemix)',
        ),
        (
            'r.POST("/videos/:request_id/remix", bodyLimit, clientRequestID, opsErrorLogger, endpointNorm, gin.HandlerFunc(apiKeyAuth), compositeTarget, requireGroupAnthropic, proxyAuthenticatedToFlowHub)',
            'r.POST("/videos/:request_id/remix", bodyLimit, clientRequestID, opsErrorLogger, endpointNorm, gin.HandlerFunc(apiKeyAuth), compositeTarget, requireGroupAnthropic, h.OpenAIGateway.FlowVideoRemix)',
        ),
        (
            'gemini.GET("/models/:model/operations/:op_id", proxyAuthenticatedToFlowHub)',
            'gemini.GET("/models/:model/operations/:op_id", h.OpenAIGateway.FlowGeminiOperationStatus)',
        ),
        (
            'gemini.GET("/operations/*opPath", proxyAuthenticatedToFlowHub)',
            'gemini.GET("/operations/*opPath", h.OpenAIGateway.FlowGeminiOperationStatus)',
        ),
        (
            'gemini.GET("/files/*fileAction", proxyAuthenticatedToFlowHub)',
            'gemini.GET("/files/*fileAction", h.OpenAIGateway.FlowGeminiFileDownload)',
        ),
        (
            'gemini.POST("/models/*modelAction", h.Gateway.GeminiV1BetaModels)',
            'gemini.POST("/models/*modelAction", flowGeminiModelsAction)',
        ),
    ]
    for old_r, new_r in remix_replacements:
        if old_r in gw_txt:
            gw_txt = gw_txt.replace(old_r, new_r, 1)
            multi_proto_patched = True

    if 'gateway.POST("/models/:model_id", flowGeminiModelsAction)' not in gw_txt and 'gateway.GET("/models/:model_id", proxyAuthenticatedToFlowHub)' in gw_txt:
        gw_txt = gw_txt.replace(
            'gateway.GET("/models/:model_id", proxyAuthenticatedToFlowHub)',
            'gateway.GET("/models/:model_id", proxyAuthenticatedToFlowHub)\n'
            '\t\tgateway.POST("/models/:model_id", flowGeminiModelsAction)',
            1,
        )
        multi_proto_patched = True

    gateway_go.write_text(gw_txt, encoding="utf-8")

    # 5. Vue frontend patch: render `Flow remaining/total` progress bar for Flow accounts.
    ui_patched = False
    frontend_src = sub2api_dir / "frontend" / "src"
    if frontend_src.is_dir():
        for vue_file in frontend_src.rglob("*.vue"):
            txt = vue_file.read_text(encoding="utf-8")
            if "gemini_shared_daily" in txt and "flow_quota_snapshot" not in txt:
                target = "if (props.account.platform !== 'gemini')"
                alt_target = 'if (props.account.platform !== "gemini")'
                snippet = (
                    "const flowSnap = (props.account.extra as any)?.flow_quota_snapshot;\n"
                    "  if (flowSnap) {\n"
                    "    return [{\n"
                    "      key: 'flow',\n"
                    "      label: `Flow ${flowSnap.remaining}/${flowSnap.total}`,\n"
                    "      utilization: flowSnap.usage_percent,\n"
                    "      resetsAt: null,\n"
                    "      color: 'indigo',\n"
                    "    }];\n"
                    "  }\n  "
                )
                if target in txt:
                    vue_file.write_text(txt.replace(target, snippet + target, 1), encoding="utf-8")
                    ui_patched = True
                    break
                if alt_target in txt:
                    vue_file.write_text(
                        txt.replace(alt_target, snippet + alt_target, 1), encoding="utf-8"
                    )
                    ui_patched = True
                    break

        # 4b. Make hardcoded '/login' & '/admin' path checks respect Vite `import.meta.env.BASE_URL`
        for rel_fe in (
            "api/client.ts",
            "components/admin/AdminComplianceDialog.vue",
            "views/setup/SetupWizardView.vue",
        ):
            fe_file = frontend_src / rel_fe
            if fe_file.is_file():
                ftxt = fe_file.read_text(encoding="utf-8")
                new_ftxt = ftxt.replace(
                    "window.location.href = '/login'",
                    "window.location.href = `${import.meta.env.BASE_URL}login`",
                ).replace(
                    "window.location.href = '/admin/settings'",
                    "window.location.href = `${import.meta.env.BASE_URL}admin/settings`",
                )
                if new_ftxt != ftxt:
                    fe_file.write_text(new_ftxt, encoding="utf-8")

        admin_req_ts = frontend_src / "api" / "adminUIRequest.ts"
        if admin_req_ts.is_file():
            artxt = admin_req_ts.read_text(encoding="utf-8")
            old_is_admin = "function isAdminPath(path: string): boolean {\n  return ("
            new_is_admin = (
                "function isAdminPath(path: string): boolean {\n"
                "  const base = (import.meta.env.BASE_URL || '/').replace(/\\/+$/, '')\n"
                "  if (base && path.startsWith(base + '/')) path = path.slice(base.length)\n"
                "  return ("
            )
            if old_is_admin in artxt and "import.meta.env.BASE_URL" not in artxt:
                admin_req_ts.write_text(artxt.replace(old_is_admin, new_is_admin, 1), encoding="utf-8")

    return {
        "base_patch_applied": base_applied,
        "ttl_48h_patched": ttl_patched,
        "multi_protocol_patched": multi_proto_patched,
        "frontend_quota_bar_patched": ui_patched,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Patch Wei-Shaw/sub2api v0.1.185 for Flow Cloud Hub.")
    parser.add_argument("--sub2api-dir", type=Path, required=True)
    parser.add_argument(
        "--patch",
        type=Path,
        default=Path(__file__).resolve().parents[2] / "patches" / "sub2api-v0.1.185-flow.patch",
    )
    args = parser.parse_args()
    res = apply_sub2api_cloud_patches(args.sub2api_dir, args.patch)
    print("Sub2API Cloud Patch Result:", res)


if __name__ == "__main__":
    main()
