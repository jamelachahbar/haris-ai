import "./TypingBubble.css";
import HarisChatIcon from '../assets/Harischaticon.png';

const TypingBubble = ({ message = "Analyzing your request..." }) => {
  return (
    <div className="jzy-chat-bubble jzy-agent">
      <div className="jzy-chat-meta">
        <span className="jzy-chat-role jzy-tag-agent">
          <span className="jzy-agent-avatar">
            <img
              src={HarisChatIcon}
              alt="Haris"
              className="jzy-agent-avatar-img"
            />
          </span>
          Haris
        </span>
      </div>
      <div className="jzy-chat-content">
        <div className="typing-indicator" role="status" aria-label="Processing">
          <div className="typing-dots">
            <span className="dot" />
            <span className="dot" />
            <span className="dot" />
          </div>
          <span className="typing-message">{message}</span>
        </div>
      </div>
    </div>
  );
};

export default TypingBubble;
