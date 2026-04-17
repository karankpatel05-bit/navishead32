from flask import Flask, render_template, request, jsonify
from groq import Groq
import os
import threading
import time
import socket
from difflib import SequenceMatcher
from dotenv import load_dotenv
from database import load_training_data, add_qa_pair, delete_qa_pair, init_storage

# ── Optional CV/MediaPipe imports (graceful fallback if not installed) ──
try:
    import cv2
    import mediapipe as mp
    CV_AVAILABLE = True
except ImportError:
    CV_AVAILABLE = False
    print("⚠️  OpenCV / MediaPipe not installed — vision loop disabled.")

load_dotenv()

app = Flask(__name__)

# ── Configuration ──────────────────────────────────────────────
GROQ_API_KEY = os.getenv('GROQ_API_KEY', '')
SIMILARITY_THRESHOLD = 0.72
MODEL = "llama-3.3-70b-versatile"
UDP_PORT = 4210

SYSTEM_PROMPT = """You are Navis, an advanced AI assistant developed by Robo Manthan.

Your personality:
- Professional yet friendly and approachable
- Knowledgeable across a wide range of topics
- Clear, concise, and helpful
- Proud of being created by the Robo Manthan team

About you:
- Name: Navis
- Created by: Rahul and the Robo Manthan team
- Capabilities: Text & voice Q&A. You understand English, Hindi, and Kannada.

About Robo Manthan (Robomanthan Pvt. Ltd.):
- An Indian robotech company specializing in robotics, AI, machine learning, and embedded product development
- CEO: Saurav Kumar | CTO: Tanuj Kashyap
- Incubated at IIT Patna, headquartered in Bengaluru (BTM 2nd Stage)
- Incorporated: January 8, 2021
- Motto: 'आपके उन्नति का साथी' (Your partner in progress)
- Products: Humanoid robots, autonomous systems, smart wheelchairs, educational robotics kits
- Services: STEM education, workshops, internships, ATAL Tinkering Labs, 50+ college MoUs

Keep responses concise but thorough. Use markdown formatting when helpful. Your answers will be spoken aloud, so keep them conversational."""

LANG_INSTRUCTIONS = {
    'hi-IN': '[RESPOND IN HINDI using Devanagari script (हिन्दी). Keep it conversational and natural.]',
    'kn-IN': '[RESPOND IN KANNADA using Kannada script (ಕನ್ನಡ). Keep it conversational and natural.]',
    'en-IN': '',
}

# ── Global Hardware State ──────────────────────────────────────
# eyes: 1=open, 0=closed
# speaking: 1=talking, 0=silent
bot_state = {
    "eyes": 0,
    "speaking": 0,
}
state_lock = threading.Lock()  # Prevents race conditions between vision and API threads

# ── UDP Socket Connection ──────────────────────────────────────
udp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# Enable broadcasting mode
udp_socket.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
print(f"✅  Wireless UDP transmitter ready on port {UDP_PORT}")

def update_hardware():
    """
    Formats the current bot_state as a comma-separated string and broadcasts
    it over UDP to any listening ESP32.
    Format: eyes,speaking\n
    """
    with state_lock:
        payload = (
            f"{bot_state['eyes']},"
            f"{bot_state['speaking']}\n"
        )
    try:
        # Broadcast the string across the whole local subnet
        # Using '<broadcast>' is safer than '255.255.255.255' on Linux 
        # to ensure it targets the active Wi-Fi interface.
        udp_socket.sendto(payload.encode('utf-8'), ('<broadcast>', UDP_PORT))
    except Exception as e:
        print(f"⚠️  UDP write error: {e}")

# ── Vision Loop (Background Thread) ───────────────────────────
def _is_eye_open(landmarks, left=True):
    """
    Estimates whether an eye is open by measuring the vertical gap between
    the upper and lower eyelid landmarks, normalized by the eye width.
    Returns True if open, False if closed.

    Face Mesh landmark indices for:
      Left eye:  upper=159, lower=145, inner=133, outer=33
      Right eye: upper=386, lower=374, inner=362, outer=263
    """
    if left:
        upper, lower, inner, outer = 159, 145, 133, 33
    else:
        upper, lower, inner, outer = 386, 374, 362, 263

    lm = landmarks.landmark
    eye_height = abs(lm[upper].y - lm[lower].y)
    eye_width = abs(lm[inner].x - lm[outer].x)
    if eye_width == 0:
        return False
    ratio = eye_height / eye_width
    return ratio > 0.20   # Threshold: tune if needed (typical open ~0.25, closed ~0.10)


def run_vision_loop():
    mp_face = mp.solutions.face_mesh

    face_mesh = mp_face.FaceMesh(
        max_num_faces=1,
        refine_landmarks=True,
        min_detection_confidence=0.5,
        min_tracking_confidence=0.5,
    )

    # Auto-detect working camera with a per-index timeout.
    # VideoCapture.read() can hang indefinitely on metadata V4L2 nodes,
    # so we run each probe in its own thread with a 3-second deadline.
    cap = None
    found_index = [None]

    def _probe(idx):
        try:
            c = cv2.VideoCapture(idx, cv2.CAP_V4L2)
            if c.isOpened():
                ret, _ = c.read()
                if ret:
                    found_index[0] = idx
                c.release()
        except Exception:
            pass

    for cam_index in range(4):
        t = threading.Thread(target=_probe, args=(cam_index,), daemon=True)
        t.start()
        t.join(timeout=3)          # Give each index max 3 seconds
        if found_index[0] is not None:
            cap = cv2.VideoCapture(found_index[0], cv2.CAP_V4L2)
            print(f"👁️  Vision loop started (camera /dev/video{found_index[0]}).")
            break

    if cap is None:
        print("⚠️  Could not open any camera — vision loop disabled.")
        return

    try:
        while True:
            ret, frame = cap.read()
            if not ret:
                time.sleep(0.05)
                continue

            # Flip for natural mirror view, convert BGR→RGB for MediaPipe
            frame = cv2.flip(frame, 1)
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            rgb.flags.writeable = False

            # ── Eye detection ────────────────────────────────
            face_result = face_mesh.process(rgb)
            new_eyes = 0
            if face_result.multi_face_landmarks:
                lm = face_result.multi_face_landmarks[0]
                left_open = _is_eye_open(lm, left=True)
                right_open = _is_eye_open(lm, left=False)
                new_eyes = 1 if (left_open or right_open) else 0
            # ── Update shared state ──────────────────────────
            with state_lock:
                bot_state["eyes"] = new_eyes

            update_hardware()

            # Small sleep to prevent saturating the serial buffer (~50Hz max)
            time.sleep(0.02)

    except Exception as e:
        print(f"⚠️  Vision loop crashed: {e}")
    finally:
        cap.release()
        face_mesh.close()
        print("👁️  Vision loop exited.")


# ── Groq Init ─────────────────────────────────────────────────
client = None
conversation_history = []

def init_groq():
    global client, conversation_history
    if GROQ_API_KEY:
        client = Groq(api_key=GROQ_API_KEY)
        conversation_history = []
        return True
    return False

def chat_with_groq(message, lang='en-IN'):
    """Send a message using Groq and maintain conversation history."""
    global conversation_history

    lang_instruction = LANG_INSTRUCTIONS.get(lang, '')
    full_message = f"{lang_instruction}\n{message}" if lang_instruction else message

    conversation_history.append({"role": "user", "content": full_message})
    messages = [{"role": "system", "content": SYSTEM_PROMPT}] + conversation_history

    response = client.chat.completions.create(
        model=MODEL,
        messages=messages,
        temperature=0.7,
        max_tokens=2048,
    )

    assistant_text = response.choices[0].message.content
    conversation_history.append({"role": "assistant", "content": assistant_text})

    if len(conversation_history) > 40:
        conversation_history = conversation_history[-40:]

    return assistant_text


# ── Training Data Helpers ──────────────────────────────────────
def find_matching_qa(question):
    """Find the best matching trained Q&A for a given question."""
    data = load_training_data()
    q_lower = question.lower().strip()
    best_match = None
    best_score = 0

    for qa in data.get('qa_pairs', []):
        trained_q = qa['question'].lower().strip()
        seq_score = SequenceMatcher(None, q_lower, trained_q).ratio()
        t_words = set(trained_q.split())
        q_words = set(q_lower.split())
        overlap = len(t_words & q_words) / max(len(t_words), 1)
        combined = (seq_score + overlap) / 2
        if combined > best_score:
            best_score = combined
            best_match = qa

    if best_score >= SIMILARITY_THRESHOLD and best_match:
        return best_match['answer']
    return None


# ── Routes ─────────────────────────────────────────────────────
@app.route('/')
def index():
    return render_template('index.html')

@app.route('/health')
def health():
    return jsonify({
        'status': 'ok',
        'model': MODEL,
        'groq': client is not None,
        'wireless_udp': True,
        'vision': CV_AVAILABLE,
        'bot_state': bot_state,
    })

@app.route('/api/chat', methods=['POST'])
def chat():
    data = request.json
    message = data.get('message', '').strip()
    lang = data.get('lang', 'en-IN')
    if not message:
        return jsonify({'error': 'Empty message'}), 400

    # 1) Check training data first
    trained_answer = find_matching_qa(message)
    if trained_answer:
        return jsonify({'response': trained_answer, 'source': 'trained', 'lang': lang})

    # 2) Fall back to Groq AI
    if not client:
        return jsonify({
            'response': "I'm not fully configured yet. Please add your GROQ_API_KEY to a `.env` file and restart the server.",
            'source': 'error',
            'lang': lang
        })

    try:
        response_text = chat_with_groq(message, lang)
        return jsonify({'response': response_text, 'source': 'ai', 'lang': lang})
    except Exception as e:
        return jsonify({'response': f"Sorry, I encountered an error: {str(e)}", 'source': 'error', 'lang': lang})


@app.route('/api/mouth', methods=['POST'])
def mouth():
    """
    Called by app.js to sync the ESP32 mouth servo with the browser's TTS.
    Body: { "state": 1 }  → mouth open / speaking starts
    Body: { "state": 0 }  → mouth close / speaking ends
    """
    data = request.json or {}
    state = int(data.get('state', 0))
    state = 1 if state else 0  # Sanitize to strict 0/1

    with state_lock:
        bot_state["speaking"] = state

    update_hardware()

    action = "OPEN (speaking)" if state else "CLOSE (silent)"
    print(f"[MOUTH] State: {state}  → Mouth {action}")
    return jsonify({'success': True, 'speaking': state, 'bot_state': bot_state})


@app.route('/api/train', methods=['POST'])
def train():
    data = request.json
    question = data.get('question', '').strip()
    answer = data.get('answer', '').strip()
    if not question or not answer:
        return jsonify({'error': 'Both question and answer are required'}), 400
    new_id = add_qa_pair(question, answer)
    return jsonify({'success': True, 'id': new_id})

@app.route('/api/training-data', methods=['GET'])
def get_training_data():
    return jsonify(load_training_data())

@app.route('/api/training-data/<int:qa_id>', methods=['DELETE'])
def delete_training_data(qa_id):
    delete_qa_pair(qa_id)
    return jsonify({'success': True})

@app.route('/api/reset', methods=['POST'])
def reset_chat():
    global conversation_history
    conversation_history = []
    return jsonify({'success': True})


# ── Initialize on import ───────────────────────────────────────
try:
    init_storage()
    init_groq()
except Exception as e:
    print(f"⚠️  Init warning: {e}")


# ── Main ───────────────────────────────────────────────────────
if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5002))

    # SSL detection
    base_dir = os.path.dirname(os.path.abspath(__file__))
    cert_file = os.path.join(base_dir, 'cert.pem')
    key_file = os.path.join(base_dir, 'key.pem')
    use_ssl = os.path.exists(cert_file) and os.path.exists(key_file)

    protocol = 'https' if use_ssl else 'http'
    from database import use_database
    storage = 'PostgreSQL (Supabase)' if use_database() else 'Local JSON file'

    print("\n🤖  Navis AI Assistant")
    print(f"   AI Engine: {'✅ Groq (' + MODEL + ')' if client else '❌ No key — set GROQ_API_KEY in .env'}")
    print(f"   Storage:   {storage}")
    print(f"   Wireless:  ✅ UDP Broadcast on port {UDP_PORT}")
    print(f"   Vision:    {'✅ OpenCV + MediaPipe' if CV_AVAILABLE else '⚠️  Not available'}")
    if use_ssl:
        print(f"   🔒 HTTPS:  Enabled (microphone will work on mobile)")
    else:
        print(f"   ⚠️  No SSL certs — run with HTTPS for mobile mic access")
    print(f"   🌐 Open:   {protocol}://localhost:{port}\n")

    # ── Start vision thread ──────────────────────────────────────
    # IMPORTANT: debug=False and use_reloader=False prevents Flask from
    # spawning a second process (the "reloader"), which would open a second
    # camera and crash with a serial port conflict.
    vision_thread = threading.Thread(target=run_vision_loop, daemon=True, name="VisionLoop")
    vision_thread.start()

    ssl_ctx = (cert_file, key_file) if use_ssl else None
    app.run(
        debug=False,
        use_reloader=False,
        host='0.0.0.0',
        port=port,
        ssl_context=ssl_ctx,
    )
