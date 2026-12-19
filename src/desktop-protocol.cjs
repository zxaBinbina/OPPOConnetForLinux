'use strict';

const PREFIX = 'OPPO_DESKTOP ';

function notificationModel(type, value, silent = false) {
  const data = typeof value === 'string' ? JSON.parse(value) : value;
  if (!data || typeof data !== 'object' || Array.isArray(data)) throw new Error('Invalid notification payload');
  const key = String(data.key ?? data.Key ?? data.verification_code ?? data.id ?? '');
  const text = value => value == null ? '' : String(value);
  let title, body, actions;
  if (type === 0) {
    title = text(data.contractedChild?.contractedTitle || data.headerView?.label || '手机通知');
    body = text(data.contractedChild?.contractedContent);
    actions = [{id: 'open', label: '打开', nativeAction: 'click'}];
  } else if (type === 1) {
    title = '手机来电';
    body = text(data.name || data.number);
    actions = [{id: 'hangup', label: '挂断', nativeAction: 'hangUp'}];
  } else if (type === 2) {
    title = text(data.verificationCodeNew || '验证码');
    body = text(data.sms_content || data.verification_code);
    actions = [{id: 'copy', label: text(data.copyVerificationCode || '复制验证码'), nativeAction: 'CopyVerificationCode'}];
  } else if (type === 3) {
    title = text(data.Title || data.title);
    body = [data.Subheading, data.Content || data.body].filter(Boolean).map(text).join('\n');
    actions = (Array.isArray(data.ActionsItems) ? data.ActionsItems : []).map((item, index) => ({
      id: 'system_' + index, label: text(item.Title || item.Text || item.Content),
      nativeAction: text(item.Key || item.ActionType || item.Action),
    })).filter(action => action.label && action.nativeAction);
  } else throw new Error('Unsupported notification type: ' + type);
  return {type, key, title, body, actions, silent};
}

function nativeNotificationAction(model, selected) {
  const action = model.actions.find(action => action.id === selected);
  if (!action || !model.key) return null;
  return {NotificationType: model.type, ActionType: action.nativeAction, key: model.key};
}

module.exports = {PREFIX, notificationModel, nativeNotificationAction};
