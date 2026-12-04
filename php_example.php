<?php
// PHP 后端调用 psd-template-render 的最小示例（服务部署在内网 127.0.0.1:8090）。
// 小程序 → PHP（鉴权、会员、计费）→ 本服务（只管渲染）。本服务不要直接暴露到公网。
const RENDER = 'http://127.0.0.1:8090';
const KEY = 'change-me';            // 与服务端环境变量 PSD_API_KEY 一致

function call_api(string $path, $body, string $ctype = 'application/json', bool $raw = false) {
    $ch = curl_init(RENDER . $path);
    curl_setopt_array($ch, [
        CURLOPT_POST => true,
        CURLOPT_POSTFIELDS => $ctype === 'application/json' ? json_encode($body, JSON_UNESCAPED_UNICODE) : $body,
        CURLOPT_HTTPHEADER => ["Content-Type: $ctype", 'X-Api-Key: ' . KEY],
        CURLOPT_RETURNTRANSFER => true,
        CURLOPT_HEADER => true,
        CURLOPT_TIMEOUT => 60,
    ]);
    $resp = curl_exec($ch);
    $code = curl_getinfo($ch, CURLINFO_HTTP_CODE);
    $hsize = curl_getinfo($ch, CURLINFO_HEADER_SIZE);
    curl_close($ch);
    $headers = substr($resp, 0, $hsize);
    $data = substr($resp, $hsize);
    if ($code !== 200) throw new RuntimeException("render api $code: $data");
    return $raw ? [$data, $headers] : json_decode($data, true);
}

// 1. 后台上传 PSD：返回模板 id + 图层清单（id、名称、类型、bbox、字体字号颜色、可换图框尺寸比例）
$tpl = call_api('/api/templates', file_get_contents('/path/to/poster.psd'), 'application/octet-stream');
$tplId = $tpl['id'];   // 存进你们的模板表

// 2. 管理员在后台勾选后保存标记（fixed / image / text），服务端顺便把固定图层预栅格化
call_api("/api/templates/$tplId/marks", ['layers' => ['106' => 'image', '108' => 'text', '111' => 'text', '112' => 'fixed']]);

// 3. 用户在小程序里上传图片、改文字后合成
[$png, $headers] = call_api("/api/templates/$tplId/render", [
    'images' => ['106' => ['data' => base64_encode(file_get_contents('/tmp/user_upload.jpg')), 'fit' => 'cover', 'focus' => [0.5, 0.4]]],
    'texts'  => ['108' => '年终大促 狂欢五折起', '111' => ['text' => '¥99', 'color' => '#ffe13c']],
    'format' => 'png',
], 'application/json', true);
file_put_contents('/var/www/uploads/result.png', $png);
// 提示信息（文字自动缩小、字体替代等）在响应头 X-Render-Warnings 里，urldecode 后是 JSON 数组
if (preg_match('/^X-Render-Warnings: (.*)$/mi', $headers, $m)) {
    $warnings = json_decode(urldecode(trim($m[1])), true);
}
