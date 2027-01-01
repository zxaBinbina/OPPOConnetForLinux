// Optional KWin 6.8 effect for authorized remote-control sessions.
// Only the output composition pass gets a cover. The ScreenCast scene view
// never receives the pixels of the cover or any replacement frames.
#include <config-kwin.h>
#include <core/backendoutput.h>
#include <core/inputdevice.h>
#include <core/outputbackend.h>
#include <core/renderbackend.h>
#include <core/rendertarget.h>
#include <core/renderviewport.h>
#include <effect/effect.h>
#include <effect/effecthandler.h>
#include <input.h>
#include <input_event.h>
#include <input_event_spy.h>
#include <main.h>
#include <opengl/glutils.h>
#include <opengl/gltexture.h>
#include <scene/scene.h>

#include <QDBusConnection>
#include <QDBusContext>
#include <QDBusMessage>
#include <QDBusServiceWatcher>
#include <QPainter>
#include <QPointer>
#include <QTimer>

namespace KWin
{
constexpr auto objectPath = "/org/oppo/Connect/RemotePrivacy";

// Do not claim a screen is covered until a masked frame has actually been
// presented on that output. A canceled page flip never calls presented().
struct CoverFeedback final : PresentationFeedback {
    std::function<void()> done;
    void presented(OutputFrame *, std::chrono::nanoseconds, PresentationMode, PresentationFeedbackFlags) override
    {
        done();
    }
};

class RemotePrivacyEffect final : public Effect, public QDBusContext, public InputEventSpy
{
    Q_OBJECT
    Q_CLASSINFO("D-Bus Interface", "org.oppo.Connect.RemotePrivacy1")
public:
    RemotePrivacyEffect()
    {
        auto bus = QDBusConnection::sessionBus();
        m_registered = bus.registerObject(objectPath, this, QDBusConnection::ExportScriptableSlots);
        m_watcher.setConnection(bus);
        m_watcher.setWatchMode(QDBusServiceWatcher::WatchForUnregistration);
        connect(&m_watcher, &QDBusServiceWatcher::serviceUnregistered, this, [this](const QString &service) {
            if (service == m_owner) {
                release();
            }
        });
        m_watchdog.setSingleShot(true);
        connect(&m_watchdog, &QTimer::timeout, this, &RemotePrivacyEffect::release);
        connect(effects, &EffectsHandler::screenLockingChanged, this, [this](bool locked) {
            if (locked) {
                release();
            }
        });
        connect(effects, &EffectsHandler::screenAdded, this, &RemotePrivacyEffect::outputsChanged);
        connect(effects, &EffectsHandler::screenRemoved, this, &RemotePrivacyEffect::outputsChanged);
    }

    ~RemotePrivacyEffect() override
    {
        if (m_registered) {
            QDBusConnection::sessionBus().unregisterObject(objectPath);
        }
        release();
        if (m_notice) {
            effects->makeOpenGLContextCurrent();
            m_notice.reset();
        }
    }

    bool isActive() const override { return !m_owner.isEmpty(); }
    bool blocksDirectScanout() const override { return isActive(); }
    int requestedEffectChainPosition() const override { return -10000; }

    void keyboardKey(KeyboardKeyEvent *event) override
    {
        // This observer is installed only during the lease. No grab, no
        // filtering, no persistence of input. Both local and remote Esc work.
        if (event->key == Qt::Key_Escape && event->state == KeyboardKeyState::Pressed) {
            QTimer::singleShot(0, this, &RemotePrivacyEffect::release);
        }
    }

    void prePaintScreen(ScreenPrePaintData &data) override
    {
        m_frame = data.frame;
        m_output = data.view ? data.view->backendOutput() : nullptr;
        m_capture = !m_frame && !m_output && data.view && data.view->inherits("KWin::FilteredSceneView")
            ? data.view : nullptr;
        effects->prePaintScreen(data);
    }

    bool paintScreen(const RenderTarget &target, const RenderViewport &viewport, int mask,
                     const Region &region, LogicalOutput *screen) override
    {
        if (!effects->paintScreen(target, viewport, mask, region, screen)) {
            return false;
        }
        if (!isActive()) {
            return true;
        }
        // In KWin 6.8 only an actual backend output has both an OutputFrame
        // and a backendOutput. ScreenCast has neither. Leave all offscreen
        // render passes alone, including screen shots.
        if (m_capture) {
            m_captureView = m_capture;
            if (!m_sawCapture) {
                m_sawCapture = true;
                QTimer::singleShot(0, this, &RemotePrivacyEffect::outputsChanged);
            }
        }
        if (!m_frame || !m_output || !m_sawCapture) {
            return true;
        }
        if (!target.framebuffer() || !paintCover(viewport)) {
            QTimer::singleShot(0, this, &RemotePrivacyEffect::release);
            return false;
        }
        if (!m_presented.contains(m_output)) {
            auto feedback = std::make_shared<CoverFeedback>();
            feedback->done = [self = QPointer(this), generation = m_generation, output = QPointer(m_output)] {
                if (self && output && generation == self->m_generation) {
                    self->m_presented.insert(output);
                }
            };
            m_frame->addFeedback(std::move(feedback), {});
        }
        return true;
    }

    void postPaintScreen() override
    {
        m_frame = nullptr;
        m_output = nullptr;
        m_capture = nullptr;
        effects->postPaintScreen();
    }

public Q_SLOTS:
    Q_SCRIPTABLE int Version() const { return 1; }

    Q_SCRIPTABLE bool Begin()
    {
        if (!calledFromDBus() || isActive() || effects->isScreenLocked() || !effects->isOpenGLCompositing()) {
            return false;
        }
        m_owner = message().service();
        if (!m_owner.startsWith(':')) {
            m_owner.clear();
            return false;
        }
        m_watcher.addWatchedService(m_owner);
        input()->installInputEventSpy(this);
        m_watchdog.start(4000);
        outputsChanged();
        return true;
    }

    Q_SCRIPTABLE int Renew()
    {
        if (!ownsLease() || effects->isScreenLocked()) {
            return 0;
        }
        // The initial lease may not be extended indefinitely if no live
        // ScreenCast pass or physical presentation was observed.
        if (!m_captureView || m_presented.isEmpty()) {
            return 1;
        }
        bool any = false;
        for (auto *output : kwinApp()->outputBackend()->outputs()) {
            if (output->isEnabled() && !output->isNonDesktop() && !output->isPlaceholder()) {
                any = true;
                if (!m_presented.contains(output)) {
                    return 1;
                }
            }
        }
        if (!any) {
            return 1;
        }
        m_watchdog.start(4000);
        return 2;
    }

    Q_SCRIPTABLE bool End()
    {
        if (!ownsLease()) {
            return false;
        }
        release();
        return true;
    }

private:
    bool ownsLease() const
    {
        return isActive() && calledFromDBus() && message().service() == m_owner;
    }

    void outputsChanged()
    {
        if (isActive()) {
            ++m_generation;
            m_presented.clear();
            effects->addRepaintFull();
        }
    }

    void release()
    {
        if (!isActive()) {
            return;
        }
        ++m_generation;
        m_watchdog.stop();
        m_watcher.removeWatchedService(m_owner);
        m_owner.clear();
        m_presented.clear();
        m_sawCapture = false;
        m_captureView = nullptr;
        input()->uninstallInputEventSpy(this);
        effects->addRepaintFull();
    }

    bool paintCover(const RenderViewport &viewport)
    {
        if (!m_notice) {
            QImage image(840, 152, QImage::Format_ARGB32_Premultiplied);
            image.fill(QColor(16, 18, 22));
            QPainter painter(&image);
            QFont font = painter.font();
            font.setPixelSize(31);
            font.setBold(true);
            painter.setFont(font);
            painter.setPen(Qt::white);
            painter.drawText(QRect(0, 0, 840, 76), Qt::AlignCenter, QStringLiteral("OPPO 互联 · 远程控制中"));
            font.setPixelSize(24);
            font.setBold(false);
            painter.setFont(font);
            painter.setPen(QColor(197, 204, 218));
            painter.drawText(QRect(0, 76, 840, 60), Qt::AlignCenter, QStringLiteral("按 Esc 恢复本机显示  /  Esc to reveal desktop"));
            painter.end();
            m_notice = GLTexture::upload(image);
            if (!m_notice) {
                return false;
            }
        }
        const auto rect = viewport.scaledRenderRect();
        const qreal factor = std::min({viewport.scale() * 0.75, rect.width() / 940., rect.height() / 220.});
        const QSizeF size = QSizeF(m_notice->size()) * factor;
        GLboolean scissor = glIsEnabled(GL_SCISSOR_TEST);
        GLboolean channels[4];
        GLfloat color[4];
        glGetFloatv(GL_COLOR_CLEAR_VALUE, color);
        glGetBooleanv(GL_COLOR_WRITEMASK, channels);
        glDisable(GL_SCISSOR_TEST);
        glColorMask(GL_TRUE, GL_TRUE, GL_TRUE, GL_TRUE);
        glClearColor(16.f / 255, 18.f / 255, 22.f / 255, 1.f);
        glClear(GL_COLOR_BUFFER_BIT);
        glClearColor(color[0], color[1], color[2], color[3]);
        ShaderBinder binder(ShaderTrait::MapTexture);
        auto matrix = viewport.projectionMatrix();
        matrix.translate(rect.x() + (rect.width() - size.width()) / 2,
                         rect.y() + (rect.height() - size.height()) / 2);
        binder.shader()->setUniform(GLShader::Mat4Uniform::ModelViewProjectionMatrix, matrix);
        m_notice->render(size);
        glColorMask(channels[0], channels[1], channels[2], channels[3]);
        if (scissor) {
            glEnable(GL_SCISSOR_TEST);
        }
        return true;
    }

    bool m_registered = false;
    QString m_owner;
    QDBusServiceWatcher m_watcher;
    QTimer m_watchdog;
    QSet<BackendOutput *> m_presented;
    quint64 m_generation = 0;
    OutputFrame *m_frame = nullptr;
    BackendOutput *m_output = nullptr;
    RenderView *m_capture = nullptr;
    QPointer<RenderView> m_captureView;
    bool m_sawCapture = false;
    std::unique_ptr<GLTexture> m_notice;
};

KWIN_EFFECT_FACTORY_SUPPORTED(RemotePrivacyEffect, "metadata.json", return effects->isOpenGLCompositing();)
}

#include "privacy.moc"
